"""The ShareBuds window and accessible device controls."""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ..controller import State
from ..models import Device
from .service import UiService

SLIDER_DEBOUNCE_MS = 120

_KIND_LABELS = {
    "bluetooth": "Bluetooth",
    "wired": "Wired",
    "usb": "USB",
    "hdmi": "HDMI",
}

_KIND_ICONS = {
    "bluetooth": "audio-headphones-symbolic",
    "wired": "audio-speakers-symbolic",
    "usb": "audio-card-symbolic",
    "hdmi": "video-display-symbolic",
}

_STATUS_CLASSES = ("status-ready", "status-active", "status-busy", "status-error")
_PILL_CLASSES = ("pill-accent", "pill-success", "pill-warning", "pill-error")


def accessible_label(widget: Gtk.Widget, label: str) -> None:
    """Attach both tooltip and accessible label to a control."""
    widget.set_tooltip_text(label)
    widget.update_property([Gtk.AccessibleProperty.LABEL], [label])


def make_slider(maximum: int, value: int, label: str, width: int = 110) -> Gtk.Scale:
    """Build a compact horizontal scale paired with an external readout label."""
    control = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, maximum, 1)
    control.set_digits(0)
    control.set_draw_value(False)
    control.set_size_request(width, -1)
    control.set_value(value)
    control.set_valign(Gtk.Align.CENTER)
    accessible_label(control, label)
    return control


def make_badge(text: str, *css_classes: str) -> Gtk.Label:
    """Create a small rounded metadata pill label (plain text, never markup)."""
    label = Gtk.Label(label=text, use_markup=False, valign=Gtk.Align.CENTER)
    label.add_css_class("badge")
    for css_class in css_classes:
        label.add_css_class(css_class)
    return label


def format_kind(kind: str) -> str:
    return _KIND_LABELS.get(kind, kind.replace("_", " ").capitalize())


def format_profile(profile: str | None) -> str | None:
    if not profile:
        return None
    lowered = profile.lower()
    if "a2dp" in lowered:
        return "A2DP"
    if "headset" in lowered or "hfp" in lowered:
        return "HFP"
    if "hsp" in lowered:
        return "HSP"
    return profile.replace("-", " ").replace("_", " ").upper()[:12]


class DeviceRow(Adw.ExpanderRow):
    """Selection, volume and synchronization controls for one physical output."""

    def __init__(self, device: Device, preference: dict, window: ShareBudsWindow) -> None:
        super().__init__(use_markup=False)
        self.add_css_class("device-row")
        self.device = device
        self.window = window
        self._pending: dict[str, tuple[int, Callable[[], bool]]] = {}
        self._updating = True
        self._snapshot: tuple[object, ...] | None = None
        self._badges_snapshot: tuple[tuple[str, str], ...] | None = None

        # Prefix: checkbox + kind icon tile
        self.checkbox = Gtk.CheckButton(
            active=device.id in window.selected_ids,
            valign=Gtk.Align.CENTER,
        )
        self.checkbox.connect("toggled", self._selection_changed)
        self.add_prefix(self.checkbox)

        self.icon_tile = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.icon_tile.set_size_request(36, 36)
        self.icon_tile.add_css_class("device-icon-tile")
        self.kind_icon = Gtk.Image(icon_name=_KIND_ICONS.get(device.kind, "audio-speakers-symbolic"))
        self.kind_icon.set_pixel_size(18)
        self.kind_icon.set_halign(Gtk.Align.CENTER)
        self.kind_icon.set_valign(Gtk.Align.CENTER)
        self.kind_icon.set_hexpand(True)
        self.kind_icon.set_vexpand(True)
        self.icon_tile.append(self.kind_icon)
        self.add_prefix(self.icon_tile)

        # Suffix: compact badges in a fixed-width slot + aligned volume slider + mute
        self.badge_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            valign=Gtk.Align.CENTER,
            halign=Gtk.Align.END,
        )
        self.badge_box.set_size_request(136, -1)
        self.badge_box.set_margin_end(8)
        self.add_suffix(self.badge_box)

        initial_volume = int(preference.get("volume", 40))
        volume_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        volume_box.set_size_request(152, -1)
        self.volume = make_slider(100, initial_volume, f"Volume for {device.name}", 104)
        self.volume_readout = Gtk.Label(label=f"{initial_volume}%", xalign=1, valign=Gtk.Align.CENTER)
        self.volume_readout.set_size_request(42, -1)
        self.volume_readout.add_css_class("readout")
        volume_box.append(self.volume)
        volume_box.append(self.volume_readout)
        self.add_suffix(volume_box)
        self.volume.connect("value-changed", self._volume_changed)

        self.mute = Gtk.ToggleButton(icon_name="audio-volume-high-symbolic", valign=Gtk.Align.CENTER)
        self.mute.add_css_class("flat")
        self.mute.add_css_class("circular")
        self.mute.add_css_class("muted-toggle")
        self.mute.connect("toggled", self._mute_changed)
        self.add_suffix(self.mute)

        # Expanded row: sync delay slider with live readout and fine nudge buttons
        initial_delay = int(preference.get("delay_ms", 0))
        delay_row = Adw.ActionRow(
            title="Sync Delay",
            subtitle="Adjust while playing until outputs sound aligned",
            use_markup=False,
        )
        delay_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        delay_controls.set_hexpand(True)

        self.delay_minus = Gtk.Button(label="-10", valign=Gtk.Align.CENTER)
        self.delay_minus.add_css_class("flat")
        self.delay_minus.add_css_class("nudge-button")
        self.delay_minus.connect("clicked", lambda *_: self._nudge_delay(-10))
        delay_controls.append(self.delay_minus)

        self.delay = make_slider(500, initial_delay, f"Delay for {device.name}", 140)
        self.delay.set_hexpand(True)
        self.delay.connect("value-changed", self._delay_changed)
        delay_controls.append(self.delay)

        self.delay_plus = Gtk.Button(label="+10", valign=Gtk.Align.CENTER)
        self.delay_plus.add_css_class("flat")
        self.delay_plus.add_css_class("nudge-button")
        self.delay_plus.connect("clicked", lambda *_: self._nudge_delay(10))
        delay_controls.append(self.delay_plus)

        self.delay_readout = Gtk.Label(label=f"{initial_delay} ms", xalign=1, valign=Gtk.Align.CENTER)
        self.delay_readout.add_css_class("readout-delay")
        delay_controls.append(self.delay_readout)

        self.delay_reset = Gtk.Button(icon_name="edit-undo-symbolic", valign=Gtk.Align.CENTER)
        self.delay_reset.add_css_class("flat")
        self.delay_reset.add_css_class("circular")
        self.delay_reset.connect("clicked", lambda *_: self._set_delay_value(0))
        delay_controls.append(self.delay_reset)

        delay_row.add_suffix(delay_controls)
        self.add_row(delay_row)

        # Expanded technical identifier row (read-only, selectable)
        self.meta_row = Adw.ActionRow(use_markup=False)
        self.meta_row.set_title("Output ID")
        self.meta_label = Gtk.Label(
            label=device.id,
            xalign=1,
            valign=Gtk.Align.CENTER,
            selectable=True,
            use_markup=False,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.meta_label.add_css_class("caption")
        self.meta_label.add_css_class("monospace")
        self.meta_label.add_css_class("device-meta-chip")
        self.meta_row.add_suffix(self.meta_label)
        self.add_row(self.meta_row)

        self._updating = False
        self.update_device(device)
        self._update_selected_style()

    def update_device(self, device: Device) -> None:
        """Update row metadata in-place, skipping unchanged GTK mutations."""
        self.device = device
        delay_ms = round(self.delay.get_value())
        snapshot = (
            device.id,
            device.name,
            device.kind,
            device.codec,
            device.profile,
            device.battery,
        )
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            self.set_title(device.name)
            self.set_title_lines(1)
            self.set_subtitle_lines(1)
            kind_text = format_kind(device.kind)
            subtitle_parts = [kind_text]
            profile_text = format_profile(device.profile)
            if profile_text:
                subtitle_parts.append(profile_text)
            self.set_subtitle(" · ".join(subtitle_parts))

            icon_name = _KIND_ICONS.get(device.kind, "audio-speakers-symbolic")
            if self.kind_icon.get_icon_name() != icon_name:
                self.kind_icon.set_from_icon_name(icon_name)

            if self.meta_label.get_text() != device.id:
                self.meta_label.set_text(device.id)

            accessible_label(self.checkbox, f"Select {device.name}")
            accessible_label(self.volume, f"Volume for {device.name} (%)")
            accessible_label(self.delay, f"Delay for {device.name} (milliseconds)")
            accessible_label(self.delay_minus, f"Decrease delay for {device.name} by 10 ms")
            accessible_label(self.delay_plus, f"Increase delay for {device.name} by 10 ms")
            accessible_label(self.delay_reset, f"Reset delay for {device.name} to 0 ms")
            muted = self.mute.get_active()
            accessible_label(self.mute, f"{'Unmute' if muted else 'Mute'} {device.name}")

        self._refresh_badges(delay_ms)

    def _refresh_badges(self, delay_ms: int) -> None:
        items: list[tuple[str, str]] = []
        if self.device.codec:
            items.append((self.device.codec, "badge-codec"))
        if self.device.battery is not None:
            css = "badge-battery-low" if self.device.battery <= 20 else "badge-battery"
            items.append((f"{self.device.battery}%", css))
        if delay_ms > 0:
            items.append((f"+{delay_ms} ms", "badge-delay"))

        key = tuple(items)
        if key == self._badges_snapshot:
            return
        self._badges_snapshot = key

        child = self.badge_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self.badge_box.remove(child)
            child = next_child

        for text, css_class in items:
            self.badge_box.append(make_badge(text, css_class))

    def _update_selected_style(self) -> None:
        if self.checkbox.get_active():
            self.add_css_class("device-selected")
        else:
            self.remove_css_class("device-selected")

    def set_muted_silent(self, muted: bool) -> None:
        """Reset mute toggle without firing service callbacks."""
        self._updating = True
        try:
            self.mute.set_active(muted)
            self.mute.set_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
            accessible_label(self.mute, f"{'Unmute' if muted else 'Mute'} {self.device.name}")
        finally:
            self._updating = False

    def _selection_changed(self, button: Gtk.CheckButton) -> None:
        self._update_selected_style()
        if not self._updating:
            self.window.select(self.device.id, button.get_active())

    def _queue(self, key: str, value: int, callback: Callable[[str, int], None]) -> None:
        if key in self._pending:
            GLib.source_remove(self._pending[key][0])

        def apply() -> bool:
            self._pending.pop(key, None)
            callback(self.device.id, value)
            return GLib.SOURCE_REMOVE

        self._pending[key] = (GLib.timeout_add(SLIDER_DEBOUNCE_MS, apply), apply)

    def _volume_changed(self, control: Gtk.Scale) -> None:
        value = round(control.get_value())
        self.volume_readout.set_text(f"{value}%")
        if self._updating:
            return
        self._queue("volume", value, self.window.service.volume)

    def _delay_changed(self, control: Gtk.Scale) -> None:
        value = round(control.get_value())
        self.delay_readout.set_text(f"{value} ms")
        self._refresh_badges(value)
        self.delay_reset.set_sensitive(value > 0 and self.delay.get_sensitive())
        if self._updating:
            return
        self._queue("delay", value, self.window.service.delay)

    def _nudge_delay(self, delta: int) -> None:
        self._set_delay_value(round(self.delay.get_value()) + delta)

    def _set_delay_value(self, target: int) -> None:
        clamped = max(0, min(500, target))
        if round(self.delay.get_value()) != clamped:
            self.delay.set_value(clamped)

    def _mute_changed(self, button: Gtk.ToggleButton) -> None:
        muted = button.get_active()
        button.set_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
        accessible_label(button, f"{'Unmute' if muted else 'Mute'} {self.device.name}")
        if self._updating:
            return
        if self.window.state is State.SHARING and not self.window._closing:
            self.window.service.mute(self.device.id, muted)

    def update_sensitivity(self, state: State, closing: bool, available: bool) -> None:
        ready = state in (State.IDLE, State.ERROR) and available and not closing
        active = state is State.SHARING and self.device.id in self.window.selected_ids and not closing
        controls_enabled = ready or active
        self.checkbox.set_sensitive(ready)
        self.volume.set_sensitive(controls_enabled)
        self.delay.set_sensitive(controls_enabled)
        self.delay_minus.set_sensitive(controls_enabled and round(self.delay.get_value()) > 0)
        self.delay_plus.set_sensitive(controls_enabled and round(self.delay.get_value()) < 500)
        self.delay_reset.set_sensitive(controls_enabled and round(self.delay.get_value()) > 0)
        self.mute.set_sensitive(active)

    def cancel_pending(self) -> None:
        for source, _ in self._pending.values():
            GLib.source_remove(source)
        self._pending.clear()

    def flush_pending(self) -> None:
        """Save a slider adjustment immediately before starting a session."""
        for source, apply in list(self._pending.values()):
            GLib.source_remove(source)
            apply()


class ShareBudsWindow(Adw.ApplicationWindow):
    """One window driven by asynchronous service notifications."""

    def __init__(self, application: Adw.Application) -> None:
        super().__init__(
            application=application,
            title="ShareBuds",
            default_width=760,
            default_height=580,
        )
        self.add_css_class("sharebuds-window")
        self.set_size_request(560, 420)
        self.state = State.IDLE
        self.selected_ids: set[str] = set()
        self.rows: dict[str, DeviceRow] = {}
        self._has_device_snapshot = False
        self._closing = False
        self._allow_close = False
        self._updating_master = False
        self._calibrating = False
        self._master_pending: int | None = None
        self._build()
        self.service = UiService(self.on_devices, self.on_state, self.on_error, self.on_info)
        self._update_controls()
        self.connect("close-request", self._request_close)
        self.service.start_monitor()

    def _action(self, name: str, callback: Callable[[], None]) -> Gio.SimpleAction:
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda *_args: callback())
        self.add_action(action)
        return action

    def _build(self) -> None:
        toolbar = Adw.ToolbarView()
        self.set_content(toolbar)

        # Header bar
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="ShareBuds", subtitle="Multi-device audio"))
        toolbar.add_top_bar(header)

        self.refresh_button = Gtk.Button(icon_name="view-refresh-symbolic")
        accessible_label(self.refresh_button, "Refresh available audio outputs")
        self.refresh_button.connect("clicked", lambda *_: self.service.refresh())
        header.pack_start(self.refresh_button)

        self.calibration_action = self._action("calibration", lambda: self.service.calibrate_toggle())
        self.diagnostics_action = self._action("diagnostics", lambda: self.service.diagnostics())
        self.restore_action = self._action("restore", lambda: self.service.restore())
        menu = Gio.Menu()
        menu.append("Calibration", "win.calibration")
        menu.append("Diagnostics", "win.diagnostics")
        menu.append("Restore Audio", "win.restore")
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        accessible_label(menu_button, "Main menu")
        header.pack_end(menu_button)

        # Main clamped content inside toast overlay
        self.overlay = Adw.ToastOverlay()
        toolbar.set_content(self.overlay)

        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=560)
        self.overlay.set_child(clamp)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_top(16)
        content.set_margin_bottom(16)
        content.set_margin_start(18)
        content.set_margin_end(18)
        clamp.set_child(content)

        # Status banner
        self.status_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.status_banner.add_css_class("status-banner")
        content.append(self.status_banner)

        self.status_indicator_stack = Gtk.Stack(valign=Gtk.Align.CENTER)
        self.status_indicator_stack.set_size_request(20, 20)
        self.status_icon = Gtk.Image(icon_name="emblem-ok-symbolic")
        self.status_icon.set_pixel_size(18)
        self.status_icon.add_css_class("status-icon")
        self.status_spinner = Gtk.Spinner(spinning=False)
        self.status_indicator_stack.add_named(self.status_icon, "icon")
        self.status_indicator_stack.add_named(self.status_spinner, "spinner")
        self.status_banner.append(self.status_indicator_stack)

        status_text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        self.status = Gtk.Label(label="Looking for audio outputs…", xalign=0, wrap=True, use_markup=False)
        self.status.add_css_class("heading")
        self.status_detail = Gtk.Label(
            label="Checking PipeWire and connected devices.",
            xalign=0,
            wrap=True,
            use_markup=False,
        )
        self.status_detail.add_css_class("caption")
        self.status_detail.add_css_class("dim-label")
        status_text_box.append(self.status)
        status_text_box.append(self.status_detail)
        self.status_banner.append(status_text_box)

        self.status_pill = Gtk.Label(label="Scanning", valign=Gtk.Align.CENTER, use_markup=False)
        self.status_pill.add_css_class("status-pill")
        self.status_banner.append(self.status_pill)

        # Outputs section header
        self.outputs_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outputs_title = Gtk.Label(label="Audio Outputs", xalign=0, hexpand=True)
        outputs_title.add_css_class("heading")
        self.outputs_count = Gtk.Label(label="", xalign=1, valign=Gtk.Align.CENTER)
        self.outputs_count.add_css_class("caption")
        self.outputs_count.add_css_class("dim-label")
        self.outputs_header.append(outputs_title)
        self.outputs_header.append(self.outputs_count)
        content.append(self.outputs_header)

        # Stack: loading / empty / error / device list
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(160)
        content.append(self.stack)

        loading_page = Adw.StatusPage(
            icon_name="audio-headphones-symbolic",
            title="Looking for audio outputs…",
            description="Checking PipeWire and connected headphones or speakers.",
        )
        loading_spinner = Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER)
        loading_spinner.set_size_request(28, 28)
        loading_page.set_child(loading_spinner)
        self.stack.add_named(loading_page, "loading")

        self.empty = Adw.StatusPage(
            icon_name="audio-headphones-symbolic",
            title="No audio outputs found",
            description="Connect headphones, earbuds, or speakers, then refresh the list.",
        )
        empty_refresh = Gtk.Button(label="Refresh Outputs", halign=Gtk.Align.CENTER)
        empty_refresh.add_css_class("pill")
        empty_refresh.connect("clicked", lambda *_: self.service.refresh())
        self.empty.set_child(empty_refresh)
        self.stack.add_named(self.empty, "empty")

        error_page = Adw.StatusPage(
            icon_name="dialog-warning-symbolic",
            title="Audio outputs unavailable",
            description="Make sure PipeWire is running, then refresh or check Diagnostics.",
        )
        error_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        error_refresh = Gtk.Button(label="Refresh Outputs")
        error_refresh.add_css_class("pill")
        error_refresh.add_css_class("suggested-action")
        error_refresh.connect("clicked", lambda *_: self.service.refresh())
        error_diag = Gtk.Button(label="Diagnostics")
        error_diag.add_css_class("pill")
        error_diag.connect("clicked", lambda *_: self.service.diagnostics())
        error_actions.append(error_refresh)
        error_actions.append(error_diag)
        error_page.set_child(error_actions)
        self.stack.add_named(error_page, "error")

        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("boxed-list")
        self.list_box.set_valign(Gtk.Align.START)
        scroll.set_child(self.list_box)
        self.stack.add_named(scroll, "devices")
        self.stack.set_visible_child_name("loading")

        # Bottom action bar
        footer_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        footer_bar.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        footer_clamp = Adw.Clamp(maximum_size=820, tightening_threshold=560)
        footer_bar.append(footer_clamp)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        footer.add_css_class("footer-bar")
        footer_clamp.set_child(footer)

        master_label = Gtk.Label(label="Master", xalign=0)
        master_label.add_css_class("heading")
        footer.append(master_label)

        self.master = make_slider(100, 100, "Master volume (%)", 110)
        self.master.set_hexpand(True)
        self.master.connect("value-changed", self._master_changed)
        footer.append(self.master)

        self.master_readout = Gtk.Label(label="100%", xalign=1, valign=Gtk.Align.CENTER)
        self.master_readout.add_css_class("readout")
        footer.append(self.master_readout)

        self.master_mute = Gtk.ToggleButton(icon_name="audio-volume-high-symbolic", valign=Gtk.Align.CENTER)
        self.master_mute.add_css_class("flat")
        self.master_mute.add_css_class("circular")
        self.master_mute.add_css_class("muted-toggle")
        accessible_label(self.master_mute, "Mute all outputs")
        self.master_mute.connect("toggled", self._master_mute_changed)
        footer.append(self.master_mute)

        self.calibrate_button = Gtk.ToggleButton(label="Calibrate", valign=Gtk.Align.CENTER)
        self.calibrate_button.add_css_class("pill")
        self.calibrate_button.add_css_class("calibrate-toggle")
        accessible_label(self.calibrate_button, "Toggle calibration click track")
        self.calibrate_button.connect("toggled", self._calibrate_clicked)
        footer.append(self.calibrate_button)

        self.share_button = Gtk.Button(label="Start Sharing", valign=Gtk.Align.CENTER)
        self.share_button.add_css_class("pill")
        self.share_button.add_css_class("suggested-action")
        self.share_button.add_css_class("primary-action")
        self.share_button.connect("clicked", self._share_clicked)
        footer.append(self.share_button)

        toolbar.add_bottom_bar(footer_bar)

    def select(self, identifier: str, active: bool) -> None:
        if active:
            self.selected_ids.add(identifier)
        else:
            self.selected_ids.discard(identifier)
        self._update_controls()

    def on_devices(self, devices: list[Device]) -> None:
        if self._closing:
            return
        self._has_device_snapshot = True
        available = {device.id for device in devices}
        for identifier in list(self.rows):
            if identifier not in available:
                row = self.rows.pop(identifier)
                row.cancel_pending()
                self.list_box.remove(row)
        preferences = self.service.preferences
        for device in devices:
            if device.id in self.rows:
                self.rows[device.id].update_device(device)
            else:
                row = DeviceRow(device, preferences.get(device.id, {}), self)
                self.rows[device.id] = row
                self.list_box.append(row)
        self._update_controls()

    def on_state(self, state: State) -> None:
        previous = self.state
        self.state = state
        if state is State.SHARING and previous is not State.SHARING:
            self.service.master_volume(0 if self.master_mute.get_active() else round(self.master.get_value()))
        if previous in (State.SHARING, State.STOPPING) and state in (State.IDLE, State.ERROR):
            self._updating_master = True
            try:
                self.master_mute.set_active(False)
                self.master_mute.set_icon_name("audio-volume-high-symbolic")
                self.master.set_value(100)
                self.master_readout.set_text("100%")
                self._set_calibrating(False)
            finally:
                self._updating_master = False
            if self._master_pending is not None:
                GLib.source_remove(self._master_pending)
                self._master_pending = None
            for row in self.rows.values():
                row.set_muted_silent(False)
        self._update_controls()

    def _set_calibrating(self, active: bool) -> None:
        self._calibrating = active
        self.calibrate_button.handler_block_by_func(self._calibrate_clicked)
        try:
            self.calibrate_button.set_active(active)
            self.calibrate_button.set_label("Stop Clicks" if active else "Calibrate")
        finally:
            self.calibrate_button.handler_unblock_by_func(self._calibrate_clicked)

    def _calibrate_clicked(self, _button: Gtk.ToggleButton) -> None:
        if self.state is State.SHARING and not self._closing:
            self.service.calibrate_toggle()

    def on_error(self, error: str) -> None:
        if self._closing:
            return
        message = str(error)
        if "\n" in message or len(message) > 120:
            self._report("ShareBuds Error", message)
        else:
            self._toast(message)

    def _toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_use_markup(False)
        self.overlay.add_toast(toast)

    def on_info(self, title: str, message: str) -> None:
        if self._closing:
            return
        if title == "Calibration":
            if "stopped" in message.lower():
                self._set_calibrating(False)
            else:
                self._set_calibrating(True)
        if title == "Diagnostics" or "\n" in message or len(message) > 120:
            self._report(title, message)
        else:
            self._toast(message)

    def _report(self, title: str, message: str) -> None:
        dialog = Adw.AlertDialog(heading=title, heading_use_markup=False)
        dialog.add_response("copy", "Copy")
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        report = Gtk.TextView(
            editable=False,
            cursor_visible=True,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
        )
        report.get_buffer().set_text(message)
        report.set_top_margin(10)
        report.set_bottom_margin(10)
        report.set_left_margin(10)
        report.set_right_margin(10)
        scroll = Gtk.ScrolledWindow(
            min_content_height=240,
            min_content_width=380,
            max_content_height=460,
            propagate_natural_height=True,
        )
        scroll.set_child(report)
        dialog.set_extra_child(scroll)

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response == "copy":
                display = Gdk.Display.get_default()
                if display is not None:
                    display.get_clipboard().set(message)
                    self._toast("Copied to clipboard.")

        dialog.connect("response", on_response)
        dialog.present(self)

    def _apply_status_style(
        self,
        banner_class: str | None,
        pill_class: str | None,
        pill_text: str,
        icon_name: str,
        spinning: bool,
    ) -> None:
        for css_class in _STATUS_CLASSES:
            self.status_banner.remove_css_class(css_class)
            self.status_icon.remove_css_class(css_class)
        if banner_class:
            self.status_banner.add_css_class(banner_class)
            self.status_icon.add_css_class(banner_class)

        for css_class in _PILL_CLASSES:
            self.status_pill.remove_css_class(css_class)
        if pill_class:
            self.status_pill.add_css_class(pill_class)
        self.status_pill.set_text(pill_text)

        if spinning:
            self.status_spinner.start()
            self.status_indicator_stack.set_visible_child_name("spinner")
        else:
            self.status_spinner.stop()
            if self.status_icon.get_icon_name() != icon_name:
                self.status_icon.set_from_icon_name(icon_name)
            self.status_indicator_stack.set_visible_child_name("icon")

    def _update_controls(self) -> None:
        total = len(self.rows)
        count = len(self.selected_ids.intersection(self.rows))
        available = self.service.available
        ready = self.state in (State.IDLE, State.ERROR) and available and not self._closing
        sharing = self.state is State.SHARING and not self._closing
        stoppable = self.state in (State.STARTING, State.SHARING) and not self._closing

        # Primary share button
        if self.state is State.STOPPING:
            self.share_button.set_label("Stopping…")
        elif self.state is State.STARTING:
            self.share_button.set_label("Stop Sharing")
        elif self.state is State.SHARING:
            self.share_button.set_label("Stop Sharing")
        else:
            self.share_button.set_label("Start Sharing")
        self.share_button.set_sensitive(stoppable or (ready and count >= 2))
        if stoppable or self.state is State.STOPPING:
            self.share_button.remove_css_class("suggested-action")
            self.share_button.add_css_class("destructive-action")
        else:
            self.share_button.remove_css_class("destructive-action")
            self.share_button.add_css_class("suggested-action")

        self.master.set_sensitive(sharing and not self.master_mute.get_active())
        self.master_mute.set_sensitive(sharing)
        self.calibrate_button.set_sensitive(sharing)
        self.calibration_action.set_enabled(sharing)
        self.diagnostics_action.set_enabled(not self._closing)
        self.restore_action.set_enabled(self.state in (State.IDLE, State.ERROR) and not self._closing)
        self.refresh_button.set_sensitive(not self._closing)
        for row in self.rows.values():
            row.update_sensitivity(self.state, self._closing, available)

        # Stack view state
        if not self._has_device_snapshot:
            self.stack.set_visible_child_name("loading")
        elif not available:
            self.stack.set_visible_child_name("error")
        elif total == 0:
            self.stack.set_visible_child_name("empty")
        else:
            self.stack.set_visible_child_name("devices")

        # Section header visibility & count
        self.outputs_header.set_visible(self._has_device_snapshot and available and total > 0)
        if total > 0:
            self.outputs_count.set_text(f"{count} of {total} selected")

        # Status banner content
        plural = "s" if count != 1 else ""
        if self._closing:
            self.status.set_text("Closing ShareBuds")
            self.status_detail.set_text("Restoring saved audio settings before exit…")
            self._apply_status_style("status-busy", "pill-accent", "Restoring", "emblem-synchronizing-symbolic", True)
        elif self.state is State.STARTING:
            self.status.set_text("Starting session…")
            self.status_detail.set_text(f"Linking {count} audio output{plural} through ShareBuds.")
            self._apply_status_style("status-busy", "pill-accent", "Starting", "emblem-synchronizing-symbolic", True)
        elif self.state is State.SHARING:
            self.status.set_text("Sharing audio")
            self.status_detail.set_text("Adjust volume or expand any output to fine-tune sync delay live.")
            self._apply_status_style("status-active", "pill-success", f"{count} active", "emblem-ok-symbolic", False)
        elif self.state is State.STOPPING:
            self.status.set_text("Stopping session…")
            self.status_detail.set_text("Restoring your default output and device settings.")
            self._apply_status_style("status-busy", "pill-accent", "Stopping", "emblem-synchronizing-symbolic", True)
        elif not self._has_device_snapshot:
            self.status.set_text("Looking for audio outputs…")
            self.status_detail.set_text("Checking PipeWire and connected devices.")
            self._apply_status_style("status-busy", None, "Scanning", "emblem-synchronizing-symbolic", True)
        elif not available:
            self.status.set_text("Audio outputs unavailable")
            self.status_detail.set_text("Check that PipeWire is running, then refresh or open Diagnostics.")
            self._apply_status_style("status-error", "pill-error", "Unavailable", "dialog-warning-symbolic", False)
        elif self.state is State.ERROR:
            self.status.set_text("Sharing stopped with an error")
            self.status_detail.set_text("Open Diagnostics for details, then try again.")
            self._apply_status_style("status-error", "pill-error", "Error", "dialog-error-symbolic", False)
        elif total == 0:
            self.status.set_text("No outputs connected")
            self.status_detail.set_text("Connect at least two headphones, earbuds, or speakers.")
            self._apply_status_style(None, None, "Empty", "audio-headphones-symbolic", False)
        elif count < 2:
            self.status.set_text("Select at least two outputs")
            self.status_detail.set_text("Tick the devices you want to play audio together.")
            self._apply_status_style(None, None, f"{count} selected", "emblem-system-symbolic", False)
        else:
            self.status.set_text("Ready to share")
            self.status_detail.set_text("Press Start Sharing to play audio on all selected outputs.")
            self._apply_status_style("status-ready", "pill-accent", f"{count} selected", "emblem-ok-symbolic", False)

    def _share_clicked(self, _button: Gtk.Button) -> None:
        if self.state in (State.STARTING, State.SHARING):
            self.service.stop()
        elif self.state in (State.IDLE, State.ERROR):
            chosen = [identifier for identifier in self.rows if identifier in self.selected_ids]
            if len(chosen) >= 2:
                for row in self.rows.values():
                    row.flush_pending()
                self.service.share(chosen)

    def _master_changed(self, control: Gtk.Scale) -> None:
        value = round(control.get_value())
        self.master_readout.set_text(f"{value}%")
        if self._updating_master:
            return
        if self._master_pending is not None:
            GLib.source_remove(self._master_pending)

        def apply() -> bool:
            self._master_pending = None
            if self.state is State.SHARING and not self.master_mute.get_active() and not self._closing:
                self.service.master_volume(value)
            return GLib.SOURCE_REMOVE

        self._master_pending = GLib.timeout_add(SLIDER_DEBOUNCE_MS, apply)

    def _master_mute_changed(self, button: Gtk.ToggleButton) -> None:
        muted = button.get_active()
        button.set_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
        accessible_label(button, "Unmute all outputs" if muted else "Mute all outputs")
        if self._updating_master:
            return
        if self.state is State.SHARING:
            self.service.master_volume(0 if muted else round(self.master.get_value()))
        self._update_controls()

    def _request_close(self, _window: Gtk.Window) -> bool:
        if self._allow_close:
            return False
        if not self._closing:
            self._closing = True
            self._update_controls()
            for row in self.rows.values():
                row.cancel_pending()
            if self._master_pending is not None:
                GLib.source_remove(self._master_pending)
                self._master_pending = None
            self.service.close(self._complete_close)
        return True

    def _complete_close(self) -> None:
        self._allow_close = True
        self.get_application().quit()

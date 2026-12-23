"""The ShareBuds window and accessible device controls."""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from ..controller import State
from ..models import Device
from .service import UiService


def accessible_label(widget: Gtk.Widget, label: str) -> None:
    widget.set_tooltip_text(label)
    widget.update_property([Gtk.AccessibleProperty.LABEL], [label])


def slider(maximum: int, value: int, label: str, width: int = 130) -> Gtk.Scale:
    control = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, maximum, 1)
    control.set_digits(0)
    control.set_draw_value(True)
    control.set_value_pos(Gtk.PositionType.RIGHT)
    control.set_size_request(width, -1)
    control.set_value(value)
    control.set_valign(Gtk.Align.CENTER)
    accessible_label(control, label)
    return control


class DeviceRow(Adw.ExpanderRow):
    """Selection, volume and synchronization controls for one physical output."""

    def __init__(self, device: Device, preference: dict, window: ShareBudsWindow) -> None:
        super().__init__(use_markup=False)
        self.device = device
        self.window = window
        self._pending: dict[str, tuple[int, Callable[[], bool]]] = {}

        self.checkbox = Gtk.CheckButton(active=device.id in window.selected_ids, valign=Gtk.Align.CENTER)
        self.checkbox.connect("toggled", self._selection_changed)
        self.add_prefix(self.checkbox)

        self.volume = slider(100, preference.get("volume", 40), f"Volume for {device.name}")
        volume_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, valign=Gtk.Align.CENTER)
        volume_label = Gtk.Label(label="Volume (%)", xalign=0)
        volume_label.add_css_class("caption")
        volume_label.add_css_class("dim-label")
        volume_box.append(volume_label)
        volume_box.append(self.volume)
        self.add_suffix(volume_box)
        self.volume.connect("value-changed", self._volume_changed)

        self.mute = Gtk.ToggleButton(icon_name="audio-volume-high-symbolic", valign=Gtk.Align.CENTER)
        self.mute.connect("toggled", self._mute_changed)
        self.add_suffix(self.mute)

        delay_row = Adw.ActionRow(title="Delay (ms)", subtitle="Adjust until playback sounds aligned")
        self.delay = slider(500, preference.get("delay_ms", 0), f"Delay for {device.name}", 200)
        self.delay.set_hexpand(True)
        self.delay.connect("value-changed", self._delay_changed)
        delay_row.add_suffix(self.delay)
        self.add_row(delay_row)
        self.update_device(device)

    def update_device(self, device: Device) -> None:
        self.device = device
        self.set_title(device.name)
        kind = {"bluetooth": "Bluetooth", "wired": "Wired", "usb": "USB", "hdmi": "HDMI"}.get(
            device.kind, device.kind.replace("_", " ").capitalize()
        )
        details = [kind, "Available"]
        if device.codec:
            details.append(device.codec)
        if device.battery is not None:
            details.append(f"Battery {device.battery}%")
        self.set_subtitle(" · ".join(details))
        accessible_label(self.checkbox, f"Select {device.name}")
        accessible_label(self.volume, f"Volume for {device.name} (%)")
        accessible_label(self.delay, f"Delay for {device.name} (milliseconds)")
        accessible_label(self.mute, f"Mute {device.name}")

    def _selection_changed(self, button: Gtk.CheckButton) -> None:
        self.window.select(self.device.id, button.get_active())

    def _queue(self, key: str, value: int, callback: Callable[[str, int], None]) -> None:
        if key in self._pending:
            GLib.source_remove(self._pending[key][0])

        def apply() -> bool:
            self._pending.pop(key, None)
            callback(self.device.id, value)
            return GLib.SOURCE_REMOVE

        self._pending[key] = (GLib.timeout_add(180, apply), apply)

    def _volume_changed(self, control: Gtk.Scale) -> None:
        self._queue("volume", round(control.get_value()), self.window.service.volume)

    def _delay_changed(self, control: Gtk.Scale) -> None:
        self._queue("delay", round(control.get_value()), self.window.service.delay)

    def _mute_changed(self, button: Gtk.ToggleButton) -> None:
        muted = button.get_active()
        button.set_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
        accessible_label(button, f"{'Unmute' if muted else 'Mute'} {self.device.name}")
        if self.window.state is State.SHARING and not self.window._closing:
            self.window.service.mute(self.device.id, muted)

    def update_sensitivity(self, state: State, closing: bool, available: bool) -> None:
        ready = state in (State.IDLE, State.ERROR) and available and not closing
        active = state is State.SHARING and self.device.id in self.window.selected_ids and not closing
        self.checkbox.set_sensitive(ready)
        self.volume.set_sensitive(ready or active)
        self.delay.set_sensitive(ready or active)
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
        super().__init__(application=application, title="ShareBuds", default_width=760, default_height=600)
        self.set_size_request(560, 400)
        self.state = State.IDLE
        self.selected_ids: set[str] = set()
        self.rows: dict[str, DeviceRow] = {}
        self._has_device_snapshot = False
        self._closing = False
        self._allow_close = False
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
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="ShareBuds"))
        toolbar.add_top_bar(header)

        self.refresh_button = Gtk.Button(label="Refresh outputs")
        accessible_label(self.refresh_button, "Refresh available audio outputs")
        self.refresh_button.connect("clicked", lambda *_: self.service.refresh())
        header.pack_end(self.refresh_button)

        self.calibration_action = self._action("calibration", lambda: self.service.calibrate_toggle())
        self.diagnostics_action = self._action("diagnostics", lambda: self.service.diagnostics())
        self.restore_action = self._action("restore", lambda: self.service.restore())
        menu = Gio.Menu()
        menu.append("Calibration", "win.calibration")
        menu.append("Diagnostics", "win.diagnostics")
        menu.append("Restore Audio", "win.restore")
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        accessible_label(menu_button, "Menu")
        header.pack_end(menu_button)

        self.overlay = Adw.ToastOverlay()
        toolbar.set_content(self.overlay)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_top(20)
        content.set_margin_bottom(20)
        content.set_margin_start(24)
        content.set_margin_end(24)
        self.overlay.set_child(content)

        self.status = Gtk.Label(label="Looking for audio outputs…", xalign=0, wrap=True)
        self.status.add_css_class("title-4")
        content.append(self.status)

        self.stack = Gtk.Stack(vexpand=True)
        content.append(self.stack)
        self.empty = Adw.StatusPage(
            icon_name="audio-headphones-symbolic",
            title="No audio outputs found",
            description="Connect headphones, earbuds or speakers, then refresh the list."
        )
        self.stack.add_named(self.empty, "empty")
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_box.add_css_class("boxed-list")
        self.list_box.set_valign(Gtk.Align.START)
        scroll.set_child(self.list_box)
        self.stack.add_named(scroll, "devices")
        self.stack.set_visible_child_name("empty")

        content.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        content.append(footer)
        footer.append(Gtk.Label(label="Master volume", xalign=0))
        self.master = slider(100, 100, "Master volume (%)", 110)
        self.master.set_hexpand(True)
        self.master.connect("value-changed", self._master_changed)
        footer.append(self.master)
        self.master_mute = Gtk.ToggleButton(icon_name="audio-volume-high-symbolic", valign=Gtk.Align.CENTER)
        accessible_label(self.master_mute, "Mute all outputs")
        self.master_mute.connect("toggled", self._master_mute_changed)
        footer.append(self.master_mute)
        self.share_button = Gtk.Button(label="Start Sharing", valign=Gtk.Align.CENTER)
        self.share_button.add_css_class("suggested-action")
        self.share_button.connect("clicked", self._share_clicked)
        footer.append(self.share_button)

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
        self.stack.set_visible_child_name("devices" if devices else "empty")
        self._update_controls()

    def on_state(self, state: State) -> None:
        previous = self.state
        self.state = state
        if state is State.SHARING and previous is not State.SHARING:
            self.service.master_volume(0 if self.master_mute.get_active() else round(self.master.get_value()))
        if previous in (State.SHARING, State.STOPPING) and state in (State.IDLE, State.ERROR):
            self.master_mute.set_active(False)
            self.master.set_value(100)
            if self._master_pending is not None:
                GLib.source_remove(self._master_pending)
                self._master_pending = None
            for row in self.rows.values():
                row.mute.set_active(False)
        self._update_controls()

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
        if title == "Diagnostics" or "\n" in message or len(message) > 120:
            self._report(title, message)
        else:
            self._toast(message)

    def _report(self, title: str, message: str) -> None:
        dialog = Adw.AlertDialog(heading=title, heading_use_markup=False)
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        report = Gtk.TextView(editable=False, cursor_visible=True, monospace=True,
                              wrap_mode=Gtk.WrapMode.WORD_CHAR)
        report.get_buffer().set_text(message)
        report.set_top_margin(8)
        report.set_bottom_margin(8)
        report.set_left_margin(8)
        report.set_right_margin(8)
        scroll = Gtk.ScrolledWindow(min_content_height=240, min_content_width=360,
                                    max_content_height=440, propagate_natural_height=True)
        scroll.set_child(report)
        dialog.set_extra_child(scroll)
        dialog.present(self)

    def _update_controls(self) -> None:
        count = len(self.selected_ids.intersection(self.rows))
        available = self.service.available
        ready = self.state in (State.IDLE, State.ERROR) and available and not self._closing
        sharing = self.state is State.SHARING and not self._closing
        stoppable = self.state in (State.STARTING, State.SHARING) and not self._closing
        self.share_button.set_label("Stop Sharing" if stoppable or self.state is State.STOPPING else "Start Sharing")
        self.share_button.set_sensitive(stoppable or (ready and count >= 2))
        if stoppable:
            self.share_button.remove_css_class("suggested-action")
            self.share_button.add_css_class("destructive-action")
        else:
            self.share_button.remove_css_class("destructive-action")
            self.share_button.add_css_class("suggested-action")
        self.master.set_sensitive(sharing and not self.master_mute.get_active())
        self.master_mute.set_sensitive(sharing)
        self.calibration_action.set_enabled(sharing)
        self.diagnostics_action.set_enabled(not self._closing)
        self.restore_action.set_enabled(self.state in (State.IDLE, State.ERROR) and not self._closing)
        self.refresh_button.set_sensitive(not self._closing)
        for row in self.rows.values():
            row.update_sensitivity(self.state, self._closing, available)

        if self._closing:
            text = "Restoring audio settings before closing…"
        elif self.state is State.STARTING:
            text = "Starting sharing…"
        elif self.state is State.SHARING:
            text = f"Sharing audio with {count} selected output{'s' if count != 1 else ''}."
        elif self.state is State.STOPPING:
            text = "Stopping sharing and restoring audio…"
        elif not self._has_device_snapshot:
            text = "Looking for audio outputs…"
        elif not available:
            text = "Audio outputs unavailable. Open Diagnostics or refresh."
        elif self.state is State.ERROR:
            text = "Sharing stopped with an error. Check Diagnostics and try again."
        elif count < 2:
            text = "Ready. Select at least two audio outputs."
        else:
            text = f"Ready. {count} audio outputs selected."
        self.status.set_text(text)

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
        if self._master_pending is not None:
            GLib.source_remove(self._master_pending)

        def apply() -> bool:
            self._master_pending = None
            if self.state is State.SHARING and not self.master_mute.get_active() and not self._closing:
                self.service.master_volume(round(control.get_value()))
            return GLib.SOURCE_REMOVE

        self._master_pending = GLib.timeout_add(180, apply)

    def _master_mute_changed(self, button: Gtk.ToggleButton) -> None:
        muted = button.get_active()
        button.set_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
        accessible_label(button, "Unmute all outputs" if muted else "Mute all outputs")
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

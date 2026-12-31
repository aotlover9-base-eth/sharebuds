"""Single-instance GTK4/libadwaita desktop application."""

from __future__ import annotations

import signal
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from .window import ShareBudsWindow


def _load_css() -> None:
    css_path = Path(__file__).with_name("style.css")
    if not css_path.is_file():
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(css_path))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


class ShareBudsApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id="org.sharebuds.ShareBuds",
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._signal_sources: list[int] = []

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        _load_css()
        for signum in (signal.SIGINT, signal.SIGTERM):
            source = GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self._request_shutdown)
            self._signal_sources.append(source)

    def do_activate(self) -> None:
        window = self.get_active_window()
        if window is None:
            window = ShareBudsWindow(self)
        window.present()

    def _request_shutdown(self) -> bool:
        window = self.get_active_window()
        if window is not None:
            window.close()
        else:
            self.quit()
        return GLib.SOURCE_CONTINUE

    def do_shutdown(self) -> None:
        for source in self._signal_sources:
            GLib.source_remove(source)
        Adw.Application.do_shutdown(self)


def launch() -> int:
    """Start or activate the existing ShareBuds desktop window."""
    return ShareBudsApplication().run([])

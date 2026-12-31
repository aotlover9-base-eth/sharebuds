"""Test the GTK service without requiring a desktop or a real audio graph."""

import threading

from sharebuds.config import Paths
from sharebuds.controller import State
from sharebuds.models import Device
from sharebuds.ui import service


def test_desktop_service_runs_audio_off_main_thread_and_restores_on_close(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "config.json", tmp_path / "state.json", tmp_path / "runtime", tmp_path / "log")
    monkeypatch.setattr(service.Paths, "from_environment", lambda: paths)
    main = threading.get_ident()
    discovered = threading.Event()
    sharing = threading.Event()
    closed = threading.Event()
    volume_changed = threading.Event()
    calls = []
    errors = []
    refreshes = 0

    # Deliver notifications immediately for the fake test; production uses
    # GLib.idle_add to marshal these callbacks back to the GTK main thread.
    monkeypatch.setattr(service.GLib, "idle_add", lambda callback: callback())

    class Backend:
        def list_devices(self):
            nonlocal refreshes
            refreshes += 1
            assert threading.get_ident() != main
            return [Device("one", "One", "one", "wired"), Device("two", "Two", "two", "usb")]

    class Controller:
        def __init__(self, backend, paths, on_state):
            self.on_state = on_state

        def set_preference(self, identifier, **changes):
            assert threading.get_ident() != main
            calls.append((identifier, changes))

        def share(self, ids, stop_requested):
            assert threading.get_ident() != main
            calls.append(("share", ids))
            self.on_state(State.STARTING)
            self.on_state(State.SHARING)
            assert stop_requested.wait(5)
            self.on_state(State.STOPPING)
            calls.append("restored")
            self.on_state(State.IDLE)

        def set_volume(self, identifier, percentage):
            assert threading.get_ident() != main
            calls.append(("volume", identifier, percentage))
            volume_changed.set()

    class Monitor:
        def __init__(self, on_change, on_error):
            self.on_change = on_change

        def start(self):
            self.on_change()

        def stop(self):
            calls.append("monitor stopped")

    monkeypatch.setattr(service, "AudioBackend", Backend)
    monkeypatch.setattr(service, "ShareController", Controller)
    monkeypatch.setattr(service, "DeviceMonitor", Monitor)

    def on_state(state):
        if state is State.SHARING:
            sharing.set()

    ui = service.UiService(lambda devices: discovered.set(), on_state, errors.append, lambda *args: None)
    ui.start_monitor()
    assert discovered.wait(2)
    assert ui.available
    assert refreshes == 1
    ui.volume("one", 55)
    ui.share(["one", "two"])
    assert sharing.wait(2)
    assert calls.index(("one", {"volume": 55})) < calls.index(("share", ["one", "two"]))
    ui.volume("one", 60)
    assert volume_changed.wait(2)
    ui.close(closed.set)
    assert closed.wait(5)
    assert "restored" in calls
    assert "monitor stopped" in calls
    assert not errors

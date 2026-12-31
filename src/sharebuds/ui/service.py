"""Connect the GTK main thread to the shared audio controller."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import Any

from gi.repository import GLib

from ..audio.backend import AudioBackend
from ..audio.monitor import DeviceMonitor
from ..calibration import calibrate
from ..config import Paths, load_settings
from ..controller import ShareController, State
from ..models import Device


class UiService:
    """Run audio operations on workers and deliver results to GTK."""

    def __init__(self, on_devices: Callable[[list[Device]], None], on_state: Callable[[State], None],
                 on_error: Callable[[str], None], on_info: Callable[[str, str], None]) -> None:
        self._on_devices = on_devices
        self._on_state = on_state
        self._on_error = on_error
        self._on_info = on_info
        self._paths = Paths.from_environment()
        self._backend = AudioBackend()
        self._controller = ShareController(self._backend, self._paths, on_state=self._state_changed)
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sharebuds-ui")
        self._monitor = DeviceMonitor(lambda: self.refresh(restart_monitor=False), self._monitor_error)
        self._preferences: dict[str, dict[str, Any]] = {}
        self._available = False
        self._state = State.IDLE
        self._closing = False
        self._refresh_pending = False
        self._refresh_again = False
        self._share_thread: threading.Thread | None = None
        self._share_stop = threading.Event()
        self._calibration_thread: threading.Thread | None = None
        self._calibration_stop = threading.Event()
        self._pending_controls: dict[tuple[str, str], tuple[object, State]] = {}
        self._controls_pending = False

    @property
    def preferences(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return deepcopy(self._preferences)

    @property
    def available(self) -> bool:
        with self._lock:
            return self._available

    def _dispatch(self, callback: Callable[..., None], *args: Any) -> None:
        def deliver() -> bool:
            callback(*args)
            return GLib.SOURCE_REMOVE
        GLib.idle_add(deliver)

    def _error(self, error: Exception | str) -> None:
        self._dispatch(self._on_error, str(error))

    def _submit(self, action: Callable[[], None]) -> None:
        def run() -> None:
            try:
                action()
            except Exception as error:
                logging.exception("Desktop operation failed")
                self._error(error)
        with self._lock:
            if not self._closing:
                self._executor.submit(run)

    def _state_changed(self, state: State) -> None:
        with self._lock:
            if state in (State.IDLE, State.ERROR) and threading.current_thread() is self._share_thread:
                # The controller publishes its final state just before its
                # session lock is released. Enable Start after share returns.
                return
            self._state = state
            if state in (State.STOPPING, State.IDLE, State.ERROR):
                self._calibration_stop.set()
        self._dispatch(self._on_state, state)

    def start_monitor(self) -> None:
        """Restore an interrupted session, then subscribe to graph events."""
        def start() -> None:
            if self._paths.state_file.exists():
                try:
                    self._controller.restore()
                except RuntimeError as error:
                    logging.warning("Startup audio recovery: %s", error)
                    self._error(error)
            self._monitor.start()
        self._submit(start)

    def _monitor_error(self, message: str) -> None:
        self._error(message)
        self.refresh(restart_monitor=False)

    def refresh(self, *, restart_monitor: bool = True) -> None:
        """Coalesce graph notifications into a single asynchronous refresh."""
        with self._lock:
            if self._closing:
                return
            if restart_monitor:
                self._monitor.start()
            if self._refresh_pending:
                self._refresh_again = True
                return
            self._refresh_pending = True
        self._submit(self._refresh_worker)

    def _refresh_worker(self) -> None:
        try:
            try:
                devices = self._backend.list_devices()
                settings = load_settings(self._paths.config_file)
                with self._lock:
                    self._available = True
                    self._preferences = settings["devices"]
            except Exception as error:
                logging.exception("Could not enumerate physical audio outputs")
                with self._lock:
                    self._available = False
                devices = []
                self._error(error)
            self._dispatch(self._on_devices, devices)
        finally:
            with self._lock:
                self._refresh_pending = False
                again = self._refresh_again
                self._refresh_again = False
            if again:
                self.refresh(restart_monitor=False)

    def share(self, ids: list[str]) -> None:
        """Start the long-running session on a dedicated worker."""
        with self._lock:
            if self._closing or self._state not in (State.IDLE, State.ERROR):
                return
            if not self._available or len(set(ids)) < 2:
                self._error("Select at least two available outputs.")
                return
            self._share_stop = threading.Event()
            stop_event = self._share_stop
            self._state = State.STARTING
        self._dispatch(self._on_state, State.STARTING)

        def launch() -> None:
            # The short-command executor processes any pending idle volume or
            # delay preferences before starting the new sharing session.
            def run() -> None:
                final_state = State.IDLE
                try:
                    self._controller.share(ids, stop_event)
                except Exception as error:
                    logging.exception("Desktop sharing failed")
                    final_state = State.ERROR
                    self._error(error)
                finally:
                    with self._lock:
                        self._share_thread = None
                    self._state_changed(final_state)
                    self.refresh()

            with self._lock:
                if self._closing:
                    return
                self._share_thread = threading.Thread(target=run, name="sharebuds-sharing")
                self._share_thread.start()
        self._submit(launch)

    def stop(self) -> None:
        with self._lock:
            if self._state not in (State.STARTING, State.SHARING):
                return
            self._share_stop.set()
            self._calibration_stop.set()
        self._state_changed(State.STOPPING)

    def delay(self, identifier: str, milliseconds: int) -> None:
        self._queue_control("delay_ms", identifier, milliseconds)

    def volume(self, identifier: str, percentage: int) -> None:
        self._queue_control("volume", identifier, percentage)

    def mute(self, identifier: str, muted: bool) -> None:
        self._queue_control("mute", identifier, muted)

    def master_volume(self, percentage: int) -> None:
        self._queue_control("master", "", percentage)

    def _queue_control(self, field: str, identifier: str, value: object) -> None:
        with self._lock:
            if self._closing or self._state not in (State.IDLE, State.ERROR, State.SHARING):
                return
            if field in ("master", "mute") and self._state is not State.SHARING:
                return
            self._pending_controls[(field, identifier)] = (value, self._state)
            if self._controls_pending:
                return
            self._controls_pending = True
        self._submit(self._drain_controls)

    def _drain_controls(self) -> None:
        while True:
            with self._lock:
                if not self._pending_controls or self._closing:
                    self._controls_pending = False
                    return
                pending = self._pending_controls
                self._pending_controls = {}
            for (field, identifier), (value, mode) in pending.items():
                try:
                    self._apply_control(field, identifier, value, mode)
                except Exception as error:
                    logging.exception("Could not update %s", field)
                    self._error(error)

    def _apply_control(self, field: str, identifier: str, value: object, mode: State) -> None:
        if mode is State.SHARING:
            with self._lock:
                if self._state is not State.SHARING:
                    return
            if field == "delay_ms":
                self._controller.set_delay(identifier, int(value))
            elif field == "volume":
                self._controller.set_volume(identifier, int(value))
            elif field == "mute":
                self._controller.set_mute(identifier, bool(value))
            elif field == "master":
                self._controller.set_master_volume(int(value))
        elif field == "delay_ms":
            self._controller.set_preference(identifier, delay_ms=int(value))
        elif field == "volume":
            self._controller.set_preference(identifier, volume=int(value))

        if field in ("delay_ms", "volume", "mute"):
            with self._lock:
                preference = self._preferences.setdefault(identifier, {"volume": 40, "delay_ms": 0})
                preference[field] = value

    def calibrate_toggle(self) -> None:
        with self._lock:
            if self._closing or self._state is not State.SHARING:
                return
            if self._calibration_thread is not None and self._calibration_thread.is_alive():
                self._calibration_stop.set()
                return
            self._calibration_stop = threading.Event()
            stop_event = self._calibration_stop

            def run() -> None:
                self._dispatch(self._on_info, "Calibration", "Adjust device delays until the clicks merge.")
                try:
                    calibrate(self._backend, self._paths, stop_event)
                except Exception as error:
                    if not stop_event.is_set():
                        logging.exception("Calibration failed")
                        self._error(error)
                finally:
                    self._dispatch(self._on_info, "Calibration", "Calibration stopped.")

            self._calibration_thread = threading.Thread(target=run, name="sharebuds-calibration")
            self._calibration_thread.start()

    def diagnostics(self) -> None:
        self._submit(lambda: self._dispatch(self._on_info, "Diagnostics", "\n\n".join(self._backend.doctor())))

    def restore(self) -> None:
        with self._lock:
            if self._closing or self._state not in (State.IDLE, State.ERROR):
                return
            self._state = State.STOPPING
        self._dispatch(self._on_state, State.STOPPING)

        def run() -> None:
            try:
                restored = self._controller.restore()
                message = "Saved audio settings restored." if restored else "No interrupted session to restore."
                self._dispatch(self._on_info, "Restore audio", message)
            except Exception as error:
                self._state_changed(State.ERROR)
                raise error
            finally:
                self.refresh()
        self._submit(run)

    def close(self, on_closed: Callable[[], None]) -> None:
        """Finish recovery and stop workers before letting GTK close its window."""
        with self._lock:
            if self._closing:
                return
            self._closing = True
            self._share_stop.set()
            self._calibration_stop.set()

        def finish() -> None:
            try:
                self._executor.shutdown(wait=True, cancel_futures=True)
                self._monitor.stop()
                with self._lock:
                    threads = (self._share_thread, self._calibration_thread)
                for thread in threads:
                    if thread is not None:
                        thread.join()
            except Exception:
                logging.exception("Desktop shutdown failed")
            finally:
                self._dispatch(on_closed)

        threading.Thread(target=finish, name="sharebuds-shutdown").start()

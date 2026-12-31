"""Coordinate a sharing session and roll back changes on exit."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from enum import Enum
from typing import Any

from .audio.backend import AudioBackend
from .audio.process import COMBINED_SINK, CombineProcess, DelayProcess
from .config import Paths, load_settings, write_json
from .control import ControlServer
from .models import Device
from .recovery import capture_volume, recover, save_journal, session_lock, stream_routes, stream_serial


class State(Enum):
    IDLE = "Idle"
    STARTING = "Starting"
    SHARING = "Sharing"
    STOPPING = "Stopping"
    ERROR = "Error"


class Cancelled(Exception):
    """The user requested a stop while the session was starting."""


def choose_a2dp(card: dict[str, Any]) -> str:
    """Find an available high-quality playback profile on a PulseAudio card."""
    profiles = card.get("profiles", {})
    available = [name for name, profile in profiles.items()
                 if name.startswith("a2dp-sink") and profile.get("available") != "no"]
    active = card.get("active_profile")
    if active in available:
        return active
    if "a2dp-sink" in available:
        return "a2dp-sink"
    if available:
        return available[0]
    raise RuntimeError(f"No available A2DP playback profile for {card['name']}. Reconnect the headphones.")


class ShareController:
    """Run the same audio-sharing lifecycle for CLI and future GTK callers."""

    def __init__(self, backend: AudioBackend, paths: Paths, on_state: Callable[[State], None] | None = None) -> None:
        self.backend = backend
        self.paths = paths
        self.state = State.IDLE
        self._on_state = on_state
        self._control_lock = threading.RLock()
        self._filters: dict[str, DelayProcess] = {}
        self._active_devices: dict[str, Device] = {}
        self._settings: dict[str, Any] = {}
        self._stop_requested: threading.Event | None = None

    def _transition(self, state: State) -> None:
        """Publish each real state change without letting an observer break cleanup."""
        with self._control_lock:
            if self.state is state:
                return
            self.state = state
        if self._on_state is not None:
            try:
                self._on_state(state)
            except Exception:
                logging.exception("ShareBuds state observer failed")

    def restore(self) -> bool:
        with session_lock(self.paths):
            self._transition(State.STOPPING)
            try:
                restored = recover(self.backend, self.paths)
            except Exception:
                self._transition(State.ERROR)
                raise
            self._transition(State.IDLE)
            return restored

    def _select(self, ids: list[str]) -> list[Device]:
        available = {device.id: device for device in self.backend.list_devices()}
        missing = [identifier for identifier in ids if identifier not in available]
        if missing:
            raise RuntimeError("Unavailable output(s): " + ", ".join(missing) + ". Run sharebuds list.")
        return [available[identifier] for identifier in ids]

    def _wait_for_devices(self, ids: list[str], stop_requested: threading.Event) -> list[Device]:
        deadline = time.monotonic() + 10
        while True:
            self._check_stop(stop_requested)
            available = {device.id: device for device in self.backend.list_devices()}
            if all(identifier in available for identifier in ids):
                devices = [available[identifier] for identifier in ids]
                if all(device.kind != "bluetooth" or (device.profile or "").startswith("a2dp-sink") for device in devices):
                    return devices
            if time.monotonic() >= deadline:
                raise RuntimeError("Timed out waiting for selected A2DP/output devices. Reconnect the devices and try again.")
            stop_requested.wait(0.2)

    @staticmethod
    def _check_stop(stop_requested: threading.Event) -> None:
        if stop_requested.is_set():
            raise Cancelled()

    def _snapshot(self, devices: list[Device]) -> tuple[dict[str, Any], dict[str, str]]:
        sinks = self.backend.list_sinks()
        sink_by_name = {sink["name"]: sink for sink in sinks}
        cards = {card["name"]: card for card in self.backend.list_cards()}
        profiles: dict[str, str] = {}
        desired_profiles: dict[str, str] = {}
        for device in devices:
            if device.kind == "bluetooth":
                if device.card is None or device.card not in cards:
                    raise RuntimeError(f"Bluetooth card unavailable for {device.name}.")
                card = cards[device.card]
                if not isinstance(card.get("active_profile"), str):
                    raise RuntimeError(f"Cannot determine active profile for {device.name}.")
                profiles[device.card] = card["active_profile"]
                desired_profiles[device.card] = choose_a2dp(card)
        if any(device.node_name not in sink_by_name for device in devices):
            raise RuntimeError("An output disappeared before sharing started. Run sharebuds list again.")
        journal = {
            "version": 1,
            "default_sink": self.backend.default_sink(),
            "configured_default": self.backend.configured_default(),
            "volumes": {device.node_name: capture_volume(sink_by_name[device.node_name]) for device in devices},
            "profiles": profiles,
            "autoswitch": self.backend.get_autoswitch() if profiles else None,
            "streams": stream_routes(sinks, self.backend.list_streams()),
        }
        return journal, desired_profiles

    def _wait_for_combined(self, process: CombineProcess, expected: set[str], stop_requested: threading.Event) -> None:
        deadline = time.monotonic() + 10
        targets: set[str] = set()
        while True:
            self._check_stop(stop_requested)
            if not process.running():
                raise RuntimeError("The PipeWire child exited. Check the ShareBuds log.")
            if any(sink["name"] == COMBINED_SINK for sink in self.backend.list_sinks()):
                targets = self.backend.combined_targets()
                if targets - expected:
                    raise RuntimeError(f"Unsafe ShareBuds audio link(s): {', '.join(sorted(targets - expected))}.")
                if targets == expected:
                    return
            if time.monotonic() >= deadline:
                logging.error("Combined output link timeout. Expected: %s. Observed: %s.", sorted(expected), sorted(targets))
                raise RuntimeError("Timed out waiting for ShareBuds to link to all selected outputs. Check the audio graph with pw-link -l.")
            stop_requested.wait(0.1)

    def _wait_for_delay(self, process: DelayProcess, target: str, stop_requested: threading.Event) -> None:
        deadline = time.monotonic() + 10
        while True:
            self._check_stop(stop_requested)
            if not process.running():
                raise RuntimeError(f"Delay filter for {target} exited. Check the ShareBuds log.")
            if any(sink["name"] == process.sink_name for sink in self.backend.list_sinks()):
                targets = self.backend.node_targets(process.output_name)
                if targets - {target}:
                    raise RuntimeError(f"Unsafe delay filter link(s): {', '.join(sorted(targets - {target}))}.")
                if targets == {target}:
                    return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out waiting for the delay filter to link to {target}.")
            stop_requested.wait(0.1)

    def _require_sharing(self) -> None:
        if self.state is not State.SHARING:
            raise RuntimeError("ShareBuds is not sharing audio.")
        if self._stop_requested is not None and self._stop_requested.is_set():
            raise RuntimeError("Sharing is stopping.")

    def _selected_device(self, identifier: str) -> Device:
        self._require_sharing()
        if identifier not in self._active_devices:
            raise RuntimeError("This output is not selected in the current session. Run sharebuds list.")
        return self._active_devices[identifier]

    @staticmethod
    def _validate_delay(milliseconds: int) -> None:
        if type(milliseconds) is not int or not 0 <= milliseconds <= 500:
            raise RuntimeError("Delay must be an integer between 0 and 500 ms.")

    @staticmethod
    def _validate_volume(percent: int) -> None:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise RuntimeError("Volume must be an integer between 0 and 100 percent.")

    def set_delay(self, identifier: str, milliseconds: int) -> None:
        """Update one active filter and persist the new delay on success."""
        with self._control_lock:
            self._selected_device(identifier)
            self._validate_delay(milliseconds)
            preference = self._settings["devices"][identifier]
            previous = preference.get("delay_ms", 0)
            process = self._filters[identifier]
            if not process.running():
                raise RuntimeError("The device's delay filter is no longer running.")
            try:
                self.backend.set_delay(process.sink_name, milliseconds)
                preference["delay_ms"] = milliseconds
                write_json(self.paths.config_file, self._settings)
            except Exception as error:
                preference["delay_ms"] = previous
                try:
                    self.backend.set_delay(process.sink_name, previous)
                except Exception as rollback_error:
                    raise RuntimeError(f"Delay adjustment failed: {error}. Could not restore the previous delay: {rollback_error}") from error
                raise

    def set_volume(self, identifier: str, percent: int) -> None:
        """Set a selected physical output's volume and remember the preference."""
        with self._control_lock:
            device = self._selected_device(identifier)
            self._validate_volume(percent)
            sink = next((item for item in self.backend.list_sinks() if item["name"] == device.node_name), None)
            if sink is None:
                raise RuntimeError("This output is unavailable. Reconnect the device to change its volume.")
            previous_volume = capture_volume(sink)["channels"]
            preference = self._settings["devices"][identifier]
            previous_preference = preference.get("volume", 40)
            try:
                self.backend.set_volume(device.node_name, percent)
                preference["volume"] = percent
                write_json(self.paths.config_file, self._settings)
            except Exception as error:
                preference["volume"] = previous_preference
                try:
                    self.backend.restore_volume(device.node_name, previous_volume)
                except Exception as rollback_error:
                    raise RuntimeError(f"Volume adjustment failed: {error}. Could not restore the previous volume: {rollback_error}") from error
                raise

    def set_mute(self, identifier: str, muted: bool) -> None:
        """Mute or unmute one selected physical output for the current session."""
        with self._control_lock:
            device = self._selected_device(identifier)
            if type(muted) is not bool:
                raise RuntimeError("Mute must be enabled or disabled.")
            self.backend.set_mute(device.node_name, muted)

    def set_master_volume(self, percent: int) -> None:
        """Change only the virtual combined sink's volume."""
        with self._control_lock:
            self._require_sharing()
            self._validate_volume(percent)
            self.backend.set_volume(COMBINED_SINK, percent)

    def set_preference(self, identifier: str, *, volume: int | None = None, delay_ms: int | None = None) -> None:
        """Save a device preference while idle without changing its audio settings."""
        with self._control_lock:
            if self.state not in (State.IDLE, State.ERROR):
                raise RuntimeError("Stop sharing before changing idle preferences.")
            if not identifier:
                raise RuntimeError("A valid output ID is required.")
            if volume is not None:
                self._validate_volume(volume)
            if delay_ms is not None:
                self._validate_delay(delay_ms)
            with session_lock(self.paths):
                settings = load_settings(self.paths.config_file)
                preference = settings["devices"].setdefault(identifier, {"volume": 40, "delay_ms": 0})
                if volume is not None:
                    preference["volume"] = volume
                if delay_ms is not None:
                    preference["delay_ms"] = delay_ms
                write_json(self.paths.config_file, settings)

    def _move_existing_streams(self, journal: dict[str, Any]) -> None:
        # Use the routes captured before creating the virtual sink: its own
        # playback branches cannot appear in this snapshot.
        streams = {int(stream["index"]): stream for stream in self.backend.list_streams()}
        for route in journal["streams"]:
            stream = streams.get(route["index"])
            if stream is not None and stream_serial(stream) == route["serial"]:
                try:
                    self.backend.move_stream(route["index"], COMBINED_SINK)
                except RuntimeError:
                    # Apps can finish playback between enumeration and a move.
                    if any(int(item["index"]) == route["index"] and stream_serial(item) == route["serial"]
                           for item in self.backend.list_streams()):
                        raise

    def _wait_for_default(self, stop_requested: threading.Event) -> None:
        deadline = time.monotonic() + 3
        while self.backend.default_sink() != COMBINED_SINK:
            self._check_stop(stop_requested)
            if time.monotonic() >= deadline:
                raise RuntimeError("The combined output did not become the default. Check wpctl status.")
            stop_requested.wait(0.1)

    def share(self, ids: list[str], stop_requested: threading.Event) -> None:
        """Share audio in the foreground until stopped, then restore settings."""
        if len(set(ids)) < 2 or len(set(ids)) != len(ids):
            raise RuntimeError("Choose at least two distinct outputs with sharebuds list.")
        with session_lock(self.paths):
            self._run(ids, stop_requested)

    def _run(self, ids: list[str], stop_requested: threading.Event) -> None:
        self._transition(State.STARTING)
        process: CombineProcess | None = None
        filters: dict[str, DelayProcess] = {}
        control: ControlServer | None = None
        journal_written = False
        failure: Exception | None = None
        stage = "recover a previous session"
        try:
            recover(self.backend, self.paths)
            stage = "check selected outputs"
            self._check_stop(stop_requested)
            devices = self._select(ids)
            settings = load_settings(self.paths.config_file)
            stage = "save existing settings"
            journal, desired_profiles = self._snapshot(devices)
            save_journal(self.paths, journal)
            journal_written = True
            stage = "switch Bluetooth devices to A2DP"
            self._check_stop(stop_requested)
            if journal["autoswitch"]:
                self.backend.set_autoswitch(False)
            for card, profile in desired_profiles.items():
                if profile != journal["profiles"][card]:
                    self.backend.card_profile(card, profile)
            devices = self._wait_for_devices(ids, stop_requested)
            stage = "set device volumes"
            # A profile change can create a new sink. Save its current volume
            # before modifying it, as well as the earlier profile's volume.
            current_sinks = {sink["name"]: sink for sink in self.backend.list_sinks()}
            for device in devices:
                sink = current_sinks.get(device.node_name)
                if sink is None:
                    raise RuntimeError(f"Output {device.name} disappeared before sharing started.")
                journal["volumes"].setdefault(device.node_name, capture_volume(sink))
            save_journal(self.paths, journal)
            for device in devices:
                preference = settings["devices"].setdefault(device.id, {"volume": 40, "delay_ms": 0})
                self.backend.set_volume(device.node_name, preference.get("volume", 40))
                self.backend.set_mute(device.node_name, False)
            stage = "start device delay filters"
            for device in devices:
                self._check_stop(stop_requested)
                delay = settings["devices"][device.id].get("delay_ms", 0)
                delay_process = DelayProcess(self.paths.runtime_dir, device.id, device.node_name, delay)
                filters[device.id] = delay_process
                delay_process.start()
                self._wait_for_delay(delay_process, device.node_name, stop_requested)
            stage = "start combined audio output"
            self._check_stop(stop_requested)
            delay_sinks = [filter_process.sink_name for filter_process in filters.values()]
            process = CombineProcess(self.paths.runtime_dir, delay_sinks, delay_mode=True)
            process.start()
            self._wait_for_combined(process, set(delay_sinks), stop_requested)
            stage = "route playback to ShareBuds"
            self.backend.set_default_sink(COMBINED_SINK)
            self._wait_for_default(stop_requested)
            self._move_existing_streams(journal)
            write_json(self.paths.config_file, settings)
            stage = "start delay control"
            control = ControlServer(self.paths.control_socket, self.set_delay)
            control.start()
            with self._control_lock:
                self._filters = filters
                self._active_devices = {device.id: device for device in devices}
                self._settings = settings
                self._stop_requested = stop_requested
            self._transition(State.SHARING)
            print("Sharing audio. Press Ctrl+C to stop and restore your settings.", flush=True)
            stage = "share audio"
            while not stop_requested.wait(0.5):
                if not process.running():
                    raise RuntimeError("The PipeWire child exited unexpectedly.")
                if any(not delay_process.running() for delay_process in filters.values()):
                    raise RuntimeError("A device delay filter exited unexpectedly.")
        except Cancelled:
            logging.info("Sharing cancelled during startup.")
        except Exception as error:
            logging.exception("Sharing failed while trying to %s", stage)
            failure = RuntimeError(f"Could not {stage}: {error}")
        finally:
            # Wait for any in-progress public control, then reject new ones.
            self._transition(State.STOPPING)
            if control is not None:
                try:
                    control.stop()
                except Exception as error:
                    logging.exception("Could not stop the delay control server")
                    failure = RuntimeError(f"{failure or 'Sharing stopped.'} {error}")
            try:
                if journal_written:
                    recover(self.backend, self.paths)
            except Exception as error:
                logging.exception("Could not restore audio settings")
                failure = RuntimeError(f"{failure or 'Sharing stopped.'} {error}")
            finally:
                if process is not None:
                    try:
                        process.stop()
                    except Exception as error:
                        logging.exception("Could not stop the PipeWire child")
                        failure = RuntimeError(f"{failure or 'Sharing stopped.'} {error}")
                for delay_process in reversed(list(filters.values())):
                    try:
                        delay_process.stop()
                    except Exception as error:
                        logging.exception("Could not stop device delay filter")
                        failure = RuntimeError(f"{failure or 'Sharing stopped.'} {error}")
            with self._control_lock:
                self._filters = {}
                self._active_devices = {}
                self._settings = {}
                self._stop_requested = None
            self._transition(State.ERROR if failure else State.IDLE)
        if failure is not None:
            raise failure

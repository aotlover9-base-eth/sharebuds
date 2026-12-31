"""Watch physical audio output changes without polling the audio graph."""

from __future__ import annotations

import codecs
import ctypes
import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable


class DumpParser:
    """Decode the sequence of JSON arrays emitted by pw-dump --monitor."""

    def __init__(self) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")()
        self._json = json.JSONDecoder()
        self._text = ""

    def feed(self, chunk: bytes) -> list[list[dict[str, Any]]]:
        self._text += self._utf8.decode(chunk)
        graphs = []
        while self._text.strip():
            self._text = self._text.lstrip()
            try:
                objects, end = self._json.raw_decode(self._text)
            except json.JSONDecodeError:
                # More bytes may be needed, even when the current chunk ends
                # on a complete line or part-way through a UTF-8 character.
                break
            if not isinstance(objects, list) or not all(isinstance(obj, dict) for obj in objects):
                raise RuntimeError("Unexpected JSON from the PipeWire device monitor.")
            graphs.append(objects)
            self._text = self._text[end:]
        if len(self._text) > 64 * 1024 * 1024:
            raise RuntimeError("PipeWire device monitor produced an unreadable JSON update.")
        return graphs

    def finish(self) -> None:
        self._text += self._utf8.decode(b"", final=True)
        if self._text.strip():
            raise RuntimeError("PipeWire device monitor ended during a JSON update.")


class DeviceChanges:
    """Remember relevant graph objects and ignore unrelated stream activity."""

    _keys = (
        "node.name", "node.description", "node.nick", "media.class",
        "device.name", "device.description", "device.nick", "device.id",
        "device.api", "device.bus", "device.profile.name", "api.bluez5.codec",
        "api.bluez5.address",
    )

    def __init__(self) -> None:
        self._objects: dict[int, dict[str, Any]] = {}

    @staticmethod
    def _relevant(object_type: str, props: dict[str, Any]) -> bool:
        if object_type == "PipeWire:Interface:Device":
            return (props.get("device.api") in ("alsa", "bluez5")
                    or str(props.get("device.name", "")).startswith(("alsa_card.", "bluez_card.")))
        if object_type != "PipeWire:Interface:Node" or props.get("media.class") != "Audio/Sink":
            return False
        name = str(props.get("node.name", ""))
        return (not name.startswith("sharebuds") and name != "auto_null"
                and (name.startswith(("alsa_output.", "bluez_output."))
                     or props.get("device.api") in ("alsa", "bluez5")))

    def update(self, objects: list[dict[str, Any]]) -> bool:
        """Return whether the UI needs to query the backend's device list again."""
        changed = False
        for obj in objects:
            object_id = obj.get("id")
            if not isinstance(object_id, int):
                continue
            before = self._objects.get(object_id)
            if obj.get("info") is None and ("info" in obj or len(obj) == 1 or obj.get("type", False) is None):
                if before is not None:
                    del self._objects[object_id]
                    changed = True
                continue
            info = obj.get("info")
            if not isinstance(info, dict):
                continue
            object_type = obj.get("type") or (before or {}).get("type")
            if object_type not in ("PipeWire:Interface:Device", "PipeWire:Interface:Node"):
                continue
            # Monitor entries can report only the fields that changed. Preserve
            # the identity of a node when it merely reports a new stream state.
            previous = before if before and before["type"] == object_type else {}
            props = dict(previous.get("props", {}))
            reported = info.get("props", {})
            if isinstance(reported, dict):
                props.update({key: reported[key] for key in self._keys if key in reported})
            if not self._relevant(object_type, props):
                if before is not None:
                    del self._objects[object_id]
                    changed = True
                continue
            current: dict[str, Any] = {"type": object_type, "props": props}
            if object_type == "PipeWire:Interface:Device":
                params = info.get("params", {})
                profile = params.get("Profile", previous.get("profile")) if isinstance(params, dict) else previous.get("profile")
                current["profile"] = profile
            if current != before:
                self._objects[object_id] = current
                changed = True
        return changed


class DeviceMonitor:
    """Signal device-list changes using PipeWire's event stream in a worker."""

    def __init__(self, on_change: Callable[[], None], on_error: Callable[[str], None]) -> None:
        self._on_change = on_change
        self._on_error = on_error
        self._stop_requested = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        """Start the worker; callbacks are invoked on that worker thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested.clear()
            self._thread = threading.Thread(target=self._run, name="sharebuds-device-monitor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Wake the monitor by stopping its child and wait for cleanup."""
        self._stop_requested.set()
        with self._lock:
            thread = self._thread
            process = self._process
        if process is not None and process.poll() is None:
            process.terminate()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
            if thread.is_alive() and process is not None and process.poll() is None:
                process.kill()
                thread.join(timeout=2)

    def _run(self) -> None:
        process = None
        try:
            if self._stop_requested.is_set():
                return
            # Refresh even when the monitor cannot connect; the backend can
            # report the reason or display its initial set of outputs.
            self._on_change()
            launcher = str(Path(__file__).resolve())
            process = subprocess.Popen(
                [sys.executable, launcher, str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            with self._lock:
                self._process = process
            if self._stop_requested.is_set():
                return
            self._watch(process)
        except (OSError, RuntimeError, UnicodeError) as error:
            if not self._stop_requested.is_set():
                self._on_error(f"Could not monitor audio outputs: {error}. Check PipeWire and try again.")
        finally:
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                else:
                    process.wait()
                if process.stdout is not None:
                    process.stdout.close()
                if process.stderr is not None:
                    process.stderr.close()
            with self._lock:
                self._process = None

    def _watch(self, process: subprocess.Popen[bytes]) -> None:
        assert process.stdout is not None and process.stderr is not None
        parser = DumpParser()
        changes = DeviceChanges()
        error_text = b""
        debounce_seconds = 0.2
        max_debounce_seconds = 0.5
        first_change_at: float | None = None
        refresh_at: float | None = None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "output")
            selector.register(process.stderr, selectors.EVENT_READ, "error")
            while selector.get_map() and not self._stop_requested.is_set():
                timeout = None if refresh_at is None else max(0.0, refresh_at - time.monotonic())
                for key, _ in selector.select(timeout):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        if key.data == "output":
                            parser.finish()
                    elif key.data == "error":
                        error_text = (error_text + chunk)[-4096:]
                    else:
                        for objects in parser.feed(chunk):
                            if changes.update(objects):
                                now = time.monotonic()
                                if first_change_at is None:
                                    first_change_at = now
                                refresh_at = min(now + debounce_seconds, first_change_at + max_debounce_seconds)
                if refresh_at is not None and time.monotonic() >= refresh_at:
                    if not self._stop_requested.is_set():
                        self._on_change()
                    first_change_at = None
                    refresh_at = None
        if not self._stop_requested.is_set():
            details = error_text.decode("utf-8", errors="replace").strip()
            raise RuntimeError(details or "PipeWire device monitor stopped unexpectedly")


def _run_monitor_child(expected_parent: int) -> None:
    """Terminate pw-dump if its owning app disappears, then exec the monitor."""
    libc = ctypes.CDLL(None, use_errno=True)
    # Linux PR_SET_PDEATHSIG, set before exec to avoid orphaned monitors.
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if os.getppid() != expected_parent:
        raise SystemExit("ShareBuds parent exited before monitoring could start.")
    os.execvp("pw-dump", ["pw-dump", "--monitor", "--no-colors"])


if __name__ == "__main__":
    _run_monitor_child(int(sys.argv[1]))

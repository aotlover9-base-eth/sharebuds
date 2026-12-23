"""Local control channel for a running sharing session."""

from __future__ import annotations

import json
import logging
import socket
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

MAX_MESSAGE_BYTES = 4096
REQUEST_TIMEOUT = 1.0
RESPONSE_TIMEOUT = 15.0


def _validate_delay(identifier: object, milliseconds: object) -> tuple[str, int]:
    if not isinstance(identifier, str) or not identifier or len(identifier) > 512:
        raise ValueError("A valid output ID is required.")
    if type(milliseconds) is not int or not 0 <= milliseconds <= 500:
        raise ValueError("Delay must be an integer from 0 to 500 ms.")
    return identifier, milliseconds


def _send(connection: socket.socket, message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(payload) > MAX_MESSAGE_BYTES:
        raise ValueError("Control message is too large.")
    connection.sendall(payload)


def _receive(connection: socket.socket, timeout: float) -> dict[str, Any]:
    """Read one bounded newline-terminated JSON message."""
    received = bytearray()
    deadline = time.monotonic() + timeout
    while len(received) < MAX_MESSAGE_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Control message timed out.")
        connection.settimeout(remaining)
        chunk = connection.recv(MAX_MESSAGE_BYTES - len(received))
        if not chunk:
            raise ValueError("Incomplete control message.")
        received.extend(chunk)
        if b"\n" in received:
            message = json.loads(received.split(b"\n", 1)[0])
            if not isinstance(message, dict):
                raise ValueError("Expected a JSON object.")
            return message
    raise ValueError("Control message is too large.")


class ControlServer:
    """Accept local delay requests while the session lock is held."""

    def __init__(self, path: Path, on_delay: Callable[[str, int], None]) -> None:
        self.path = path
        self.on_delay = on_delay
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._identity: tuple[int, int] | None = None

    def start(self) -> None:
        """Bind a private socket, replacing a stale socket from an old session."""
        if self._listener is not None or self._stopping.is_set():
            raise RuntimeError("Control server has already been started or stopped.")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            existing = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode):
                raise RuntimeError(f"The control socket path is occupied: {self.path}")
            self.path.unlink()

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.path))
            info = self.path.lstat()
            self._identity = (info.st_dev, info.st_ino)
            self.path.chmod(0o600)
            listener.listen(4)
            listener.settimeout(0.2)
            self._listener = listener
            self._thread = threading.Thread(
                target=self._serve, args=(listener,), name="sharebuds-control", daemon=True
            )
            self._thread.start()
        except Exception:
            listener.close()
            self._listener = None
            self._thread = None
            self._remove_socket()
            raise

    def _remove_socket(self) -> None:
        try:
            info = self.path.lstat()
            if self._identity == (info.st_dev, info.st_ino):
                self.path.unlink()
        except FileNotFoundError:
            pass
        self._identity = None

    def stop(self) -> None:
        """Stop accepting requests without waiting indefinitely for a callback."""
        self._stopping.set()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        self._remove_socket()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            self._thread = None

    def _serve(self, listener: socket.socket) -> None:
        while not self._stopping.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if not self._stopping.is_set():
                    logging.exception("ShareBuds control socket stopped accepting requests")
                return
            with connection:
                try:
                    request = _receive(connection, REQUEST_TIMEOUT)
                    identifier, delay = _validate_delay(request.get("id"), request.get("delay_ms"))
                    if self._stopping.is_set():
                        raise RuntimeError("Sharing is stopping. Start a new share to adjust delays.")
                    self.on_delay(identifier, delay)
                    response = {"ok": True}
                except (ValueError, TimeoutError) as error:
                    response = {"ok": False, "error": str(error)[:512]}
                except Exception as error:
                    logging.exception("ShareBuds delay request failed")
                    response = {"ok": False, "error": str(error)[:512]}
                try:
                    connection.settimeout(REQUEST_TIMEOUT)
                    _send(connection, response)
                except (OSError, ValueError):
                    # The client may have been interrupted before the reply arrived.
                    logging.debug("Delay client disconnected before receiving its response.")


def request_delay(path: Path, identifier: str, milliseconds: int) -> None:
    """Update a device's delay through the active session's control socket."""
    identifier, milliseconds = _validate_delay(identifier, milliseconds)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(RESPONSE_TIMEOUT)
        try:
            connection.connect(str(path))
            _send(connection, {"id": identifier, "delay_ms": milliseconds})
            response = _receive(connection, RESPONSE_TIMEOUT)
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise RuntimeError("No active sharing session. Run sharebuds share first.") from error
        except TimeoutError as error:
            raise RuntimeError("The delay request timed out. Check the running share.") from error
        except (OSError, ValueError) as error:
            raise RuntimeError(f"Could not communicate with the running share: {error}") from error
    if response.get("ok") is not True:
        raise RuntimeError(str(response.get("error", "The sharing session rejected the delay update.")))

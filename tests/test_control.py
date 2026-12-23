"""Test live delay control over a private, local socket with no audio changes."""

import socket
import stat
from unittest.mock import MagicMock

import pytest

from sharebuds.control import ControlServer, request_delay
from sharebuds import control


@pytest.fixture
def socket_path(tmp_path):
    # Some coding sandboxes forbid binding any Unix socket. Probe this
    # separately so a production socket permission bug still fails the test.
    probe = tmp_path / "probe.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        try:
            listener.bind(str(probe))
        except PermissionError:
            pytest.skip("Environment does not permit Unix socket bind; run in the desktop terminal.")
    probe.unlink()
    return tmp_path / "control.sock"


def test_control_request_and_cleanup(socket_path):
    # Simulate a prior interrupted session leaving the socket file behind.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
        stale.bind(str(socket_path))
    requests = []
    server = ControlServer(socket_path, lambda identifier, delay: requests.append((identifier, delay)))
    server.start()
    try:
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        request_delay(socket_path, "one", 120)
        assert requests == [("one", 120)]
        with pytest.raises(ValueError, match="0 to 500"):
            request_delay(socket_path, "one", 501)
    finally:
        server.stop()
    assert not socket_path.exists()
    with pytest.raises(RuntimeError, match="No active sharing session"):
        request_delay(socket_path, "one", 120)


def test_control_callback_failure(socket_path):
    def callback(identifier, delay):
        raise RuntimeError("That output is unavailable.")

    server = ControlServer(socket_path, callback)
    server.start()
    try:
        with pytest.raises(RuntimeError, match="That output is unavailable"):
            request_delay(socket_path, "missing", 1)
    finally:
        server.stop()


def test_control_preserves_non_socket(tmp_path):
    path = tmp_path / "control.sock"
    path.write_text("example")
    server = ControlServer(path, lambda identifier, delay: None)
    with pytest.raises(RuntimeError, match="occupied"):
        server.start()
    assert path.read_text() == "example"


def test_client_protocol_with_mock_socket(monkeypatch, tmp_path):
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.recv.side_effect = [b'{"ok":', b'true}\n']
    monkeypatch.setattr(control.socket, "socket", lambda *args: connection)
    path = tmp_path / "control.sock"
    request_delay(path, "one", 120)
    connection.connect.assert_called_once_with(str(path))
    connection.sendall.assert_called_once_with(b'{"id": "one", "delay_ms": 120}\n')


def test_invalid_delay_rejected_before_connecting(tmp_path):
    with pytest.raises(ValueError, match="0 to 500"):
        request_delay(tmp_path / "control.sock", "one", 501)

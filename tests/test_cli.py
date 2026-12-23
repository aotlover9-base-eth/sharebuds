"""CLI tests exercise fake backends without touching system audio."""

import signal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sharebuds import cli


@pytest.fixture
def fake_backend(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    backend = Mock()
    monkeypatch.setattr(cli, "AudioBackend", lambda: backend)
    return backend


def test_list_outputs(fake_backend, capsys):
    fake_backend.list_devices.return_value = [
        SimpleNamespace(
            id="AA:BB:00:00:00:01",
            kind="bluetooth",
            name="Buds\n\x1b[A",
            codec="SBC",
            battery=80,
            profile="a2dp-sink",
        )
    ]
    assert cli.main(["list"]) == 0
    output = capsys.readouterr().out
    assert "AA:BB:00:00:00:01" in output
    assert "Buds\\u000a\\u001b[A" in output
    assert "Battery 80%" in output


def test_doctor_without_runtime(fake_backend, monkeypatch, capsys):
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    fake_backend.doctor.return_value = ["PipeWire: available"]
    assert cli.main(["doctor"]) == 0
    assert "PipeWire: available" in capsys.readouterr().out


@pytest.mark.parametrize("ids", [["one"], ["one", "one"]])
def test_share_requires_distinct_ids(fake_backend, ids):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["share", *ids])
    assert exit_info.value.code == 2


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_share_signals_request_stop(fake_backend, monkeypatch, signum):
    previous_handler = signal.getsignal(signum)
    controller = Mock()

    def share(ids, stop_requested):
        assert ids == ["one", "two"]
        assert not stop_requested.is_set()
        signal.getsignal(signum)(signum, None)
        assert stop_requested.is_set()

    controller.share.side_effect = share
    monkeypatch.setattr(cli, "ShareController", lambda backend, paths: controller)
    assert cli.main(["share", "one", "two"]) == 0
    assert signal.getsignal(signum) == previous_handler


def test_restore(fake_backend, monkeypatch, capsys):
    controller = Mock()
    controller.restore.return_value = True
    monkeypatch.setattr(cli, "ShareController", lambda backend, paths: controller)
    assert cli.main(["restore"]) == 0
    controller.restore.assert_called_once_with()
    assert "Saved audio settings restored." in capsys.readouterr().out


def test_failure_is_logged(fake_backend, tmp_path, capsys):
    fake_backend.list_devices.side_effect = RuntimeError("Audio service unavailable.")
    assert cli.main(["list"]) == 1
    output = capsys.readouterr().err
    assert "Audio service unavailable." in output
    assert "Traceback" not in output
    log_file = tmp_path / "state/sharebuds/sharebuds.log"
    assert "RuntimeError: Audio service unavailable." in log_file.read_text()


def test_delay_cli(fake_backend, monkeypatch, tmp_path, capsys):
    request = Mock()
    monkeypatch.setattr(cli, "request_delay", request)
    assert cli.main(["delay", "one", "120"]) == 0
    request.assert_called_once_with(tmp_path / "runtime/sharebuds/control.sock", "one", 120)
    assert "120 ms" in capsys.readouterr().out


@pytest.mark.parametrize("milliseconds", ["-1", "501", "1.5"])
def test_delay_cli_invalid(fake_backend, milliseconds):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["delay", "one", milliseconds])
    assert exit_info.value.code == 2


def test_calibration_cli(fake_backend, monkeypatch, capsys):
    def run(backend, paths, stop_requested):
        assert backend is fake_backend
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        assert stop_requested.is_set()

    monkeypatch.setattr(cli, "calibrate", run)
    assert cli.main(["calibrate"]) == 0
    assert "Calibration stopped." in capsys.readouterr().out


def test_default_and_explicit_gui_launch(fake_backend, monkeypatch):
    from sharebuds.ui import app
    launch = Mock(return_value=0)
    monkeypatch.setattr(app, "launch", launch)
    assert cli.main([]) == 0
    assert cli.main(["gui"]) == 0
    assert launch.call_count == 2

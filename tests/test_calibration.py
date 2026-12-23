"""Check generated calibration audio and repeat control with a fake backend."""

import struct
import threading
import wave
from unittest.mock import Mock

import pytest

from sharebuds.audio.process import COMBINED_SINK
from sharebuds.calibration import calibrate, write_click
from sharebuds.config import Paths


def test_click_wav(tmp_path):
    path = tmp_path / "click.wav"
    write_click(path)
    with wave.open(str(path), "rb") as audio:
        assert audio.getnchannels() == 2
        assert audio.getsampwidth() == 2
        assert audio.getframerate() == 48000
        assert 0 < audio.getnframes() < 4800
        samples = struct.unpack(f"<{audio.getnframes() * 2}h", audio.readframes(audio.getnframes()))
    assert 0 < max(abs(sample) for sample in samples) <= 3276
    assert samples[::2] == samples[1::2]


def test_calibration_plays_through_backend(tmp_path):
    paths = Paths(tmp_path / "config.json", tmp_path / "state.json", tmp_path, tmp_path / "log")
    backend = Mock()
    backend.list_sinks.return_value = [{"name": COMBINED_SINK}]
    stop = threading.Event()

    def play(path):
        assert path.exists()
        stop.set()

    backend.play_calibration_click.side_effect = play
    calibrate(backend, paths, stop)
    backend.play_calibration_click.assert_called_once()
    assert not list(tmp_path.glob("calibration-*"))


def test_calibration_rejects_inactive_share(tmp_path):
    paths = Paths(tmp_path / "config.json", tmp_path / "state.json", tmp_path, tmp_path / "log")
    backend = Mock()
    backend.list_sinks.return_value = []
    with pytest.raises(RuntimeError, match="No active ShareBuds"):
        calibrate(backend, paths, threading.Event())
    backend.play_calibration_click.assert_not_called()

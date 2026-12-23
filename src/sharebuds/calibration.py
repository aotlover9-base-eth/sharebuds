"""Make a quiet, repeating calibration click through the combined sink."""

from __future__ import annotations

import math
import struct
import tempfile
import threading
import time
import wave
from pathlib import Path

from .audio.backend import AudioBackend
from .audio.process import COMBINED_SINK
from .config import Paths


def write_click(path: Path) -> None:
    """Generate a short stereo, 48 kHz PCM click at low amplitude."""
    rate = 48000
    frames = bytearray()
    for index in range(int(rate * 0.012)):
        elapsed = index / rate
        # A rapidly decaying tone produces a short, identifiable click.
        sample = round(3276 * math.sin(2 * math.pi * 1500 * elapsed) * math.exp(-500 * elapsed))
        frames.extend(struct.pack("<hh", sample, sample))
    with wave.open(str(path), "wb") as output:
        output.setnchannels(2)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(frames)


def require_combined_sink(backend: AudioBackend) -> None:
    if not any(sink["name"] == COMBINED_SINK for sink in backend.list_sinks()):
        raise RuntimeError("No active ShareBuds combined output. Run sharebuds share first.")


def calibrate(backend: AudioBackend, paths: Paths, stop_requested: threading.Event) -> None:
    """Play one click per second until the user stops calibration."""
    require_combined_sink(backend)
    with tempfile.TemporaryDirectory(prefix="calibration-", dir=paths.runtime_dir) as directory:
        click = Path(directory) / "click.wav"
        write_click(click)
        print("Calibration active. Adjust device delays in another terminal. Press Ctrl+C to stop.", flush=True)
        while not stop_requested.is_set():
            require_combined_sink(backend)
            started = time.monotonic()
            backend.play_calibration_click(click)
            stop_requested.wait(max(0.0, 1.0 - (time.monotonic() - started)))

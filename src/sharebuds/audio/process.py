"""Generate and run a PipeWire combine-stream client for selected outputs."""

from __future__ import annotations

import json
import hashlib
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from typing import Any


COMBINED_SINK = "sharebuds_combined"
APPLICATION_NAME = "ShareBuds"
APPLICATION_ID = "org.sharebuds.ShareBuds"
DELAY_SINK_PREFIX = "sharebuds.delay."
DELAY_OUTPUT_PREFIX = "sharebuds.out."
COMBINE_OUTPUT_PREFIX = "sharebuds.combine.out"

logger = logging.getLogger(__name__)


def _literal_match(name: str) -> str:
    """Keep a node name literal in a PipeWire property match rule."""
    # PipeWire treats an initial tilde as a regex and ! as negation.
    # For those names, use an anchored POSIX regex with literal characters.
    if name.startswith(("~", "!")):
        metacharacters = r".\^$*+?{}[]|()"
        escaped = "".join("\\" + char if char in metacharacters else char for char in name)
        return "~^" + escaped + "$"
    return name


def _validate_physical_name(name: str) -> None:
    if not name or "\x00" in name or name == COMBINED_SINK or name.startswith("sharebuds."):
        raise ValueError(f"Invalid physical output node name: {name!r}")


def _safe_stream_properties() -> dict[str, Any]:
    """Properties that keep a playback branch bound to its intended sink."""
    return {
        "application.name": APPLICATION_NAME,
        "application.id": APPLICATION_ID,
        "node.dont-fallback": True,
        "node.dont-move": True,
        "node.dont-reconnect": True,
        "node.passive": True,
        "state.restore-target": False,
        "state.restore-props": False,
    }


def _standalone_config(module: str, args: dict[str, Any]) -> dict[str, Any]:
    """Common client context needed to load one audio processing module."""

    # The context and its infrastructure modules follow the installed
    # filter-chain.conf. No daemon or PipeWire socket is created here.
    return {
        "context.properties": {"application.name": APPLICATION_NAME, "log.level": 3},
        "context.spa-libs": {
            "audio.convert.*": "audioconvert/libspa-audioconvert",
            "support.*": "support/libspa-support",
        },
        "context.modules": [
            {"name": "libpipewire-module-rt", "flags": ["ifexists", "nofail"]},
            {"name": "libpipewire-module-protocol-native"},
            {"name": "libpipewire-module-client-node"},
            {"name": "libpipewire-module-adapter"},
            {"name": module, "args": args},
        ],
    }


def combine_config(
    sink_names: list[str], *, delay_mode: bool = False, latency_compensate: bool = True,
) -> dict[str, Any]:
    """Match selected physical sinks, or dynamically match owned delay sinks."""
    if len(set(sink_names)) < 2 or len(set(sink_names)) != len(sink_names):
        raise ValueError("Select at least two distinct output node names.")

    stream_props = {**_safe_stream_properties(), "sharebuds.role": "combine-output"}
    rules = []
    if delay_mode:
        for name in sink_names:
            if not name.startswith(DELAY_SINK_PREFIX) or "\x00" in name:
                raise ValueError(f"Invalid delay sink name: {name!r}")
        # The registry advertises the sink name and media class. Other
        # application-specific properties may exist only in node info, so
        # requiring them in stream.rules can prevent any streams from forming.
        # The controller separately verifies the resulting target set.
        rules.append({
            "matches": [{
                "media.class": "Audio/Sink",
                "node.name": "~^sharebuds[.]delay[.].*$",
            }],
            "actions": {"create-stream": {}},
        })
        stream_props.update({
            "node.name": COMBINE_OUTPUT_PREFIX,
            "media.name": "ShareBuds combine output",
        })
    else:
        for index, name in enumerate(sink_names):
            _validate_physical_name(name)
            rules.append({
                "matches": [{"media.class": "Audio/Sink", "node.name": _literal_match(name)}],
                "actions": {"create-stream": {
                    "node.name": f"sharebuds.out.{index}",
                    "target.object": name,
                }},
            })

    return _standalone_config("libpipewire-module-combine-stream", {
        "combine.mode": "sink",
        "node.name": COMBINED_SINK,
        "node.description": APPLICATION_NAME,
        "combine.latency-compensate": latency_compensate,
        "combine.props": {"audio.position": ["FL", "FR"]},
        "stream.props": stream_props,
        "stream.rules": rules,
    })


def delay_names(device_id: str) -> tuple[str, str]:
    """Return stable PipeWire names that do not expose a Bluetooth address."""
    identifier = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return DELAY_SINK_PREFIX + identifier, DELAY_OUTPUT_PREFIX + identifier


def delay_config(device_id: str, target_name: str, delay_ms: int) -> dict[str, Any]:
    """Make a stereo delay filter that can only link to its physical output."""
    _validate_physical_name(target_name)
    if type(delay_ms) is not int or not 0 <= delay_ms <= 500:
        raise ValueError("Delay must be between 0 and 500 milliseconds.")
    sink_name, output_name = delay_names(device_id)
    nodes = [
        {
            "type": "builtin", "name": channel, "label": "delay",
            "config": {"max-delay": 1.0, "latency": 0.0},
            "control": {"Delay (s)": delay_ms / 1000, "Feedback": 0.0, "Feedforward": 0.0},
        }
        for channel in ("dl", "dr")
    ]
    return _standalone_config("libpipewire-module-filter-chain", {
        "node.description": "ShareBuds delay",
        "audio.channels": 2,
        "audio.position": ["FL", "FR"],
        "filter.graph": {
            "nodes": nodes,
            "inputs": ["dl:In", "dr:In"],
            "outputs": ["dl:Out", "dr:Out"],
        },
        "capture.props": {
            "node.name": sink_name,
            "media.class": "Audio/Sink",
            "application.name": APPLICATION_NAME,
            "application.id": APPLICATION_ID,
            "sharebuds.role": "delay-sink",
            "priority.session": 0,
            "audio.position": ["FL", "FR"],
        },
        "playback.props": {
            **_safe_stream_properties(),
            "node.name": output_name,
            "target.object": target_name,
            "sharebuds.role": "delay-output",
            "audio.position": ["FL", "FR"],
        },
    })


class _PipeWireProcess:
    """Own one PipeWire client and its private configuration file."""

    def __init__(self, runtime_dir: Path, config_prefix: str) -> None:
        self.runtime_dir = runtime_dir
        self._config_prefix = config_prefix
        self._config_path: Path | None = None
        self._process: subprocess.Popen[str] | None = None
        self._log_thread: threading.Thread | None = None

    def _configuration(self) -> dict[str, Any]:
        raise NotImplementedError

    def start(self) -> None:
        """Write a private configuration and start the child process."""
        if self._process is not None:
            raise RuntimeError("The PipeWire child has already been started.")

        config = self._configuration()
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix=self._config_prefix, suffix=".conf",
                dir=self.runtime_dir, delete=False,
            ) as file:
                self._config_path = Path(file.name)
                json.dump(config, file, ensure_ascii=False, indent=2)
                file.write("\n")

            launcher = Path(__file__).with_name("_child.py")
            self._process = subprocess.Popen(
                [sys.executable, str(launcher), str(os.getpid()), str(self._config_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                start_new_session=True,
            )
            self._log_thread = threading.Thread(
                target=self._read_logs, args=(self._process,), daemon=True,
            )
            self._log_thread.start()
            logger.info("Started PipeWire child with PID %s", self._process.pid)
        except BaseException:
            self.stop()
            raise

    @staticmethod
    def _read_logs(process: subprocess.Popen[str]) -> None:
        """Drain child output into the application's log in the background."""
        if process.stdout is not None:
            with process.stdout:
                for line in process.stdout:
                    logger.info("PipeWire child: %s", line.rstrip())

    def running(self) -> bool:
        """Return whether the owned child is still alive."""
        return self._process is not None and self._process.poll() is None

    def stop(self) -> None:
        """Stop and reap the child, and remove only its generated config."""
        try:
            process = self._process
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                logger.info("PipeWire child exited with status %s", process.returncode)
        finally:
            self._process = None
            if self._log_thread is not None:
                if self._log_thread.ident is not None:
                    self._log_thread.join(timeout=2)
                self._log_thread = None
            if self._config_path is not None:
                self._config_path.unlink(missing_ok=True)
                self._config_path = None


class CombineProcess(_PipeWireProcess):
    """Run the virtual sink that forwards audio to all selected outputs."""

    def __init__(
        self, runtime_dir: Path, sink_names: list[str], *, delay_mode: bool = False,
        latency_compensate: bool = True,
    ) -> None:
        super().__init__(runtime_dir, "combine-")
        self.sink_names = list(sink_names)
        self.delay_mode = delay_mode
        self.latency_compensate = latency_compensate

    def _configuration(self) -> dict[str, Any]:
        return combine_config(self.sink_names, delay_mode=self.delay_mode, latency_compensate=self.latency_compensate)


class DelayProcess(_PipeWireProcess):
    """Run one device's independently owned delay filter."""

    def __init__(self, runtime_dir: Path, device_id: str, target_name: str, delay_ms: int) -> None:
        super().__init__(runtime_dir, "delay-")
        self.device_id = device_id
        self.target_name = target_name
        self.delay_ms = delay_ms
        self.sink_name, self.output_name = delay_names(device_id)

    def _configuration(self) -> dict[str, Any]:
        return delay_config(self.device_id, self.target_name, self.delay_ms)

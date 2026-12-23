"""Generate and run a PipeWire combine-stream client for selected outputs."""

from __future__ import annotations

import json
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


def combine_config(sink_names: list[str]) -> dict[str, Any]:
    """Make a standalone config matching exactly the selected sink names."""
    if len(set(sink_names)) < 2 or len(set(sink_names)) != len(sink_names):
        raise ValueError("Select at least two distinct output node names.")
    for name in sink_names:
        if not name or "\x00" in name or name == COMBINED_SINK or name.startswith("sharebuds."):
            raise ValueError(f"Invalid physical output node name: {name!r}")

    rules = []
    for index, name in enumerate(sink_names):
        rules.append({
            "matches": [{"media.class": "Audio/Sink", "node.name": _literal_match(name)}],
            "actions": {"create-stream": {
                "node.name": f"sharebuds.out.{index}",
                "target.object": name,
            }},
        })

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
            {
                "name": "libpipewire-module-combine-stream",
                "args": {
                    "combine.mode": "sink",
                    "node.name": COMBINED_SINK,
                    "node.description": APPLICATION_NAME,
                    "combine.latency-compensate": True,
                    "combine.props": {"audio.position": ["FL", "FR"]},
                    "stream.props": {
                        "application.name": APPLICATION_NAME,
                        "application.id": APPLICATION_ID,
                        "node.dont-fallback": True,
                        "node.dont-move": True,
                        "node.dont-reconnect": True,
                        "node.passive": True,
                        "state.restore-target": False,
                        "state.restore-props": False,
                    },
                    "stream.rules": rules,
                },
            },
        ],
    }


class CombineProcess:
    """Own one PipeWire client and its private configuration file."""

    def __init__(self, runtime_dir: Path, sink_names: list[str]) -> None:
        self.runtime_dir = runtime_dir
        self.sink_names = list(sink_names)
        self._config_path: Path | None = None
        self._process: subprocess.Popen[str] | None = None
        self._log_thread: threading.Thread | None = None

    def start(self) -> None:
        """Write a private configuration and start the child process."""
        if self._process is not None:
            raise RuntimeError("The PipeWire child has already been started.")

        config = combine_config(self.sink_names)
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="combine-", suffix=".conf",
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
            self._process = None

        if self._log_thread is not None:
            if self._log_thread.ident is not None:
                self._log_thread.join(timeout=2)
            self._log_thread = None

        if self._config_path is not None:
            self._config_path.unlink(missing_ok=True)
            self._config_path = None

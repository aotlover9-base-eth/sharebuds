"""User-owned settings and paths shared by the CLI and desktop app."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Paths:
    config_file: Path
    state_file: Path
    runtime_dir: Path
    log_file: Path

    @classmethod
    def from_environment(cls) -> Paths:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            raise RuntimeError("XDG_RUNTIME_DIR is missing. Run ShareBuds in your desktop session.")
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "sharebuds"
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "sharebuds"
        return cls(config / "config.json", state / "state.json", Path(runtime) / "sharebuds", state / "sharebuds.log")

    @property
    def lock_file(self) -> Path:
        return self.runtime_dir / "session.lock"

    @property
    def control_socket(self) -> Path:
        return self.runtime_dir / "control.sock"


def write_json(path: Path, value: Any) -> None:
    """Replace a JSON file atomically, even if the app is interrupted."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(value, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        # Commit the directory entry as well as the file contents.
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_settings(path: Path) -> dict[str, Any]:
    """Load saved device preferences, backing up malformed settings."""
    defaults: dict[str, Any] = {"devices": {}, "groups": {}}
    if not path.exists():
        return defaults
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError("Expected a JSON object")
        devices = settings.get("devices", {})
        groups = settings.get("groups", {})
        if not isinstance(devices, dict) or not isinstance(groups, dict):
            raise ValueError("Expected device and group objects")
        for preference in devices.values():
            if not isinstance(preference, dict):
                raise ValueError("Invalid device preference")
            volume = preference.get("volume", 40)
            delay = preference.get("delay_ms", 0)
            if type(volume) is not int or not 0 <= volume <= 100:
                raise ValueError("Invalid saved volume")
            if type(delay) is not int or not 0 <= delay <= 500:
                raise ValueError("Invalid saved delay")
        for members in groups.values():
            if not isinstance(members, list) or not all(isinstance(member, str) for member in members):
                raise ValueError("Invalid saved group")
        return {**settings, "devices": devices, "groups": groups}
    except (ValueError, UnicodeError) as error:
        backup = path.with_suffix(".json.damaged")
        while backup.exists():
            backup = backup.with_name(backup.name + ".bak")
        path.rename(backup)
        logging.warning("Settings were damaged (%s). Backed up to %s; using defaults.", error, backup)
        return defaults

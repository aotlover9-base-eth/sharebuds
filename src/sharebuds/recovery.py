"""Persistent recovery journal and single-session lock."""

from __future__ import annotations

import fcntl
import json
import logging
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .audio.backend import AudioBackend
from .audio.process import APPLICATION_ID, COMBINED_SINK
from .config import Paths, write_json


@contextmanager
def session_lock(paths: Paths) -> Iterator[None]:
    """Prevent two processes from changing audio settings concurrently."""
    paths.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with paths.lock_file.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("ShareBuds is already running. Stop that session first.") from error
        yield


def sink_names(sinks: list[dict[str, Any]]) -> dict[int, str]:
    return {int(sink["index"]): sink["name"] for sink in sinks}


def stream_serial(stream: dict[str, Any]) -> str | None:
    serial = stream.get("properties", {}).get("object.serial")
    return str(serial) if serial is not None else None


def stream_is_owned(stream: dict[str, Any]) -> bool:
    properties = stream.get("properties", {})
    names = (properties.get("node.name", ""), properties.get("application.name", ""))
    return (properties.get("application.id") == APPLICATION_ID
            or properties.get("sharebuds.role") in ("combine-output", "delay-output", "delay-sink")
            or any(str(name).lower().startswith("sharebuds") for name in names))


def stream_routes(sinks: list[dict[str, Any]], streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names = sink_names(sinks)
    return [
        {"index": int(stream["index"]), "serial": stream_serial(stream), "sink": names[int(stream["sink"])]}
        for stream in streams
        if int(stream["sink"]) in names and not stream_is_owned(stream)
    ]


def capture_volume(sink: dict[str, Any]) -> dict[str, Any]:
    """Capture exact per-channel PulseAudio volume values and mute state."""
    volume = sink.get("volume")
    if not isinstance(volume, dict) or not volume:
        raise RuntimeError(f"Cannot read volume for {sink.get('name', 'unknown output')}.")
    values = [int(channel["value"]) for channel in volume.values()]
    return {"channels": values, "mute": bool(sink.get("mute", False))}


def read_journal(path: Path) -> dict[str, Any]:
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(journal, dict) or journal.get("version") != 1:
            raise ValueError("Unsupported recovery file")
        if not isinstance(journal["default_sink"], str):
            raise ValueError("Invalid saved default sink")
        configured = journal["configured_default"]
        if configured is not None and not isinstance(configured, str):
            raise ValueError("Invalid configured default sink")
        if not isinstance(journal["volumes"], dict) or not isinstance(journal["profiles"], dict):
            raise ValueError("Invalid saved device settings")
        if not isinstance(journal["streams"], list):
            raise ValueError("Invalid saved stream routes")
        if journal["autoswitch"] is not None and type(journal["autoswitch"]) is not bool:
            raise ValueError("Invalid saved Bluetooth setting")
        for volume in journal["volumes"].values():
            if not isinstance(volume["channels"], list) or not volume["channels"]:
                raise ValueError("Invalid saved volume")
            if any(type(value) is not int or value < 0 for value in volume["channels"]):
                raise ValueError("Invalid saved volume")
            if type(volume["mute"]) is not bool:
                raise ValueError("Invalid saved mute state")
        if any(not isinstance(profile, str) for profile in journal["profiles"].values()):
            raise ValueError("Invalid saved profile")
        for stream in journal["streams"]:
            if type(stream["index"]) is not int or not isinstance(stream["sink"], str):
                raise ValueError("Invalid saved stream route")
            if stream["serial"] is not None and not isinstance(stream["serial"], str):
                raise ValueError("Invalid saved stream identity")
        return journal
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise RuntimeError(f"Could not read recovery file {path}: {error}. Keep this file for manual recovery.") from error


def recover(backend: AudioBackend, paths: Paths) -> bool:
    """Restore a saved session. Retain the journal if any restoration fails."""
    if not paths.state_file.exists():
        return False
    journal = read_journal(paths.state_file)
    errors: list[str] = []

    def attempt(description: str, action: Any) -> bool:
        try:
            action()
            return True
        except (RuntimeError, OSError, ValueError) as error:
            logging.exception("Recovery: %s", description)
            errors.append(f"{description}: {error}")
            return False

    # Restore volume on sinks that currently exist, before changing profiles.
    # A profile change may remove a sink and recreate an earlier one.
    def restore_volumes() -> None:
        available = {sink["name"]: sink for sink in backend.list_sinks()}
        for name, volume in list(journal["volumes"].items()):
            if name not in available:
                continue
            def restore_one() -> None:
                current = capture_volume(available[name])
                if current["channels"] != volume["channels"]:
                    backend.restore_volume(name, volume["channels"])
                if current["mute"] != volume["mute"]:
                    backend.set_mute(name, volume["mute"])
            if attempt(f"restore volume of {name}", restore_one):
                del journal["volumes"][name]
                save_journal(paths, journal)

    attempt("find current outputs", restore_volumes)

    profiles_changed = False

    def restore_profiles() -> None:
        nonlocal profiles_changed
        cards = {card["name"]: card for card in backend.list_cards()}
        for name, profile in list(journal["profiles"].items()):
            if name not in cards:
                errors.append(f"Bluetooth card {name} is unavailable; reconnect it and run sharebuds restore.")
            else:
                if cards[name].get("active_profile") != profile:
                    if not attempt(f"restore profile of {name}", lambda c=name, p=profile: backend.card_profile(c, p)):
                        continue
                    profiles_changed = True
                del journal["profiles"][name]
                save_journal(paths, journal)

    # Keep the active profile if its current volume could not be restored.
    # A later retry can still reach that sink, rather than losing it.
    if not errors and journal["profiles"]:
        attempt("find audio cards", restore_profiles)
    if profiles_changed:
        deadline = time.monotonic() + 3
        while journal["volumes"] and not errors:
            attempt("find outputs after restoring profiles", restore_volumes)
            if not journal["volumes"] or time.monotonic() >= deadline:
                break
            time.sleep(0.15)
    for name in journal["volumes"]:
        errors.append(f"Volume of {name} has not been restored; reconnect it and run sharebuds restore.")

    if journal["autoswitch"] is not None:
        if attempt("restore automatic Bluetooth profile switching", lambda: backend.set_autoswitch(journal["autoswitch"])):
            journal["autoswitch"] = None
            save_journal(paths, journal)

    attempt("restore previous default output", lambda: backend.set_default_sink(journal["configured_default"]))

    def restore_streams() -> None:
        names = sink_names(backend.list_sinks())
        available = set(names.values())
        saved = {route["index"]: route for route in journal["streams"]}
        default = backend.default_sink()
        if default == COMBINED_SINK and journal["default_sink"] in available:
            default = journal["default_sink"]
        for stream in backend.list_streams():
            if stream_is_owned(stream):
                continue
            index = int(stream["index"])
            route = saved.get(index)
            current = names.get(int(stream["sink"]))
            target = None
            if route is not None and route["serial"] == stream_serial(stream) and route["sink"] in available:
                target = route["sink"]
            elif current == COMBINED_SINK and default in available and default != COMBINED_SINK:
                target = default
            if target is not None and target != current:
                attempt(f"restore playback stream {index}", lambda: backend.move_stream(index, target))

    attempt("restore playback routes", restore_streams)
    if errors:
        raise RuntimeError("Audio recovery is incomplete. " + " ".join(errors) + f" Recovery file: {paths.state_file}")
    paths.state_file.unlink(missing_ok=True)
    logging.info("Audio settings restored.")
    return True


def save_journal(paths: Paths, journal: dict[str, Any]) -> None:
    write_json(paths.state_file, journal)

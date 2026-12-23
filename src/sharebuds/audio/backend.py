"""Read and change PipeWire audio settings using the installed command tools."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from ..models import Device
from .process import APPLICATION_ID, COMBINED_SINK

AUTOSWITCH_SETTING = "bluetooth.autoswitch-to-headset-profile"
CONFIGURED_DEFAULT = "default.configured.audio.sink"
MAC_PATTERN = re.compile(r"([0-9a-f]{2}(?:[:_][0-9a-f]{2}){5})", re.IGNORECASE)


def run_command(*args: str) -> str:
    """Run a system command with a timeout and readable failures."""
    try:
        result = subprocess.run(
            list(args), capture_output=True, text=True, timeout=10,
            env={**os.environ, "LC_ALL": "C"}, check=False,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"{args[0]} is not installed. Run sharebuds doctor.") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Could not run {args[0]}: {error}. Check your audio services.") from error
    if result.returncode:
        reason = result.stderr.strip() or result.stdout.strip() or f"exit status {result.returncode}"
        raise RuntimeError(f"{' '.join(args)} failed: {reason}. Check your audio services and run sharebuds doctor.")
    return result.stdout.strip()


def json_list(output: str, source: str) -> list[dict[str, Any]]:
    """Validate the top-level object list returned by a graph command."""
    try:
        entries = json.loads(output)
    except ValueError as error:
        raise RuntimeError(f"Could not decode JSON from {source}. Check its installed version.") from error
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise RuntimeError(f"Unexpected JSON from {source}. Check its installed version.")
    return entries


def properties(entry: dict[str, Any]) -> dict[str, Any]:
    """Read the property dictionary of a PulseAudio object."""
    value = entry.get("properties")
    return value if isinstance(value, dict) else {}


def bluetooth_address(entry: dict[str, Any]) -> str | None:
    """Read the stable Bluetooth address from a sink or card."""
    props = properties(entry)
    for candidate in (props.get("api.bluez5.address"), entry.get("name"), props.get("device.string")):
        match = MAC_PATTERN.search(str(candidate or ""))
        if match:
            return match.group(1).replace("_", ":").upper()
    return None


def device_for_sink(sink: dict[str, Any], cards: dict[str, dict[str, Any]]) -> Device | None:
    """Convert one hardware sink into a device; ignore virtual and dummy sinks."""
    name = sink.get("name")
    if not isinstance(name, str) or name == "auto_null" or name.startswith("sharebuds"):
        return None
    sink_props = properties(sink)
    card_index = str(sink.get("card"))
    card = cards.get(card_index, {})
    # PipeWire's PulseAudio server may omit the Pulse card index from its
    # sink JSON. Bluetooth nodes and cards still share the same MAC address.
    address = bluetooth_address(sink)
    if address and (name.startswith("bluez_output.") or sink_props.get("device.api") == "bluez5"
                    or sink_props.get("device.bus") == "bluetooth"):
        card = cards.get(address, card)
    props = {**properties(card), **sink_props}
    bus = str(props.get("device.bus", "")).lower()
    api = str(props.get("device.api", "")).lower()
    card_name = card.get("name")
    profile = card.get("active_profile")
    description = str(sink.get("description") or props.get("node.description") or name)
    identifier = name
    codec = None
    if name.startswith("bluez_output.") or api == "bluez5" or bus == "bluetooth":
        kind = "bluetooth"
        address = address or bluetooth_address(card)
        if address is None:
            return None
        identifier = address
        codec = props.get("api.bluez5.codec") or None
    elif name.startswith("alsa_output.") or api == "alsa":
        port = str(sink.get("active_port", ""))
        if "hdmi" in (name + " " + port).lower():
            kind = "hdmi"
        elif bus == "usb" or name.startswith("alsa_output.usb-"):
            kind = "usb"
        else:
            kind = "wired"
    else:
        return None
    return Device(identifier, description, name, kind, card_name, profile, codec)


class AudioBackend:
    """Access the system audio graph for sharing, recovery and diagnostics."""

    def list_sinks(self) -> list[dict[str, Any]]:
        return json_list(run_command("pactl", "--format=json", "list", "sinks"), "pactl list sinks")

    def list_streams(self) -> list[dict[str, Any]]:
        return json_list(run_command("pactl", "--format=json", "list", "sink-inputs"), "pactl list sink-inputs")

    def list_cards(self) -> list[dict[str, Any]]:
        return json_list(run_command("pactl", "--format=json", "list", "cards"), "pactl list cards")

    def list_devices(self) -> list[Device]:
        sinks = self.list_sinks()
        cards = {}
        for card in self.list_cards():
            cards[str(card["index"])] = card
            cards[card["name"]] = card
            if card["name"].startswith("bluez_card.") or properties(card).get("device.api") == "bluez5":
                address = bluetooth_address(card)
                if address:
                    cards[address] = card
        devices: dict[str, Device] = {}
        for sink in sinks:
            device = device_for_sink(sink, cards)
            if device is not None:
                previous = devices.get(device.id)
                if previous is None or (device.profile or "").startswith("a2dp-sink"):
                    devices[device.id] = device
        return sorted(devices.values(), key=lambda device: device.name.casefold())

    def default_sink(self) -> str:
        return run_command("pactl", "get-default-sink")

    def configured_default(self) -> str | None:
        graph = json_list(run_command("pw-dump", "--no-colors"), "pw-dump")
        for entry in graph:
            if entry.get("type") != "PipeWire:Interface:Metadata":
                continue
            if entry.get("props", {}).get("metadata.name") != "default":
                continue
            for metadata in entry.get("metadata", []):
                if metadata.get("subject") != 0 or metadata.get("key") != CONFIGURED_DEFAULT:
                    continue
                value = metadata.get("value")
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError as error:
                        raise RuntimeError("Cannot decode the configured default audio output.") from error
                if isinstance(value, dict) and isinstance(value.get("name"), str):
                    return value["name"]
                raise RuntimeError("Cannot identify the configured default audio output.")
            return None
        raise RuntimeError("WirePlumber's default metadata is missing. Run sharebuds doctor.")

    def set_default_sink(self, name: str | None) -> None:
        # WirePlumber remembers an explicit preference separately from the
        # currently available default. Restore that preference even if the
        # saved device has become disconnected.
        if name is None:
            run_command("pw-metadata", "-n", "default", "-d", "0", CONFIGURED_DEFAULT)
        elif any(sink["name"] == name for sink in self.list_sinks()):
            run_command("pactl", "set-default-sink", name)
        elif name == COMBINED_SINK:
            raise RuntimeError("The ShareBuds output disappeared before it could become the default.")
        else:
            value = json.dumps({"name": name})
            run_command("pw-metadata", "-n", "default", "0", CONFIGURED_DEFAULT, value, "Spa:String:JSON")

    def combined_targets(self) -> set[str]:
        """Identify sinks wired to our playback branches in the PipeWire graph."""
        graph = json_list(run_command("pw-dump", "--no-colors"), "pw-dump")
        nodes = {
            entry["id"]: entry.get("info", {}).get("props", {})
            for entry in graph if entry.get("type") == "PipeWire:Interface:Node"
        }
        branches = {
            node_id for node_id, props in nodes.items()
            if str(props.get("node.name", "")).startswith("sharebuds.out.")
            or (props.get("application.id") == APPLICATION_ID
                and props.get("media.class") == "Stream/Output/Audio")
        }
        targets: set[str] = set()
        for entry in graph:
            if entry.get("type") != "PipeWire:Interface:Link":
                continue
            info = entry.get("info", {})
            if info.get("output-node-id") in branches:
                target = nodes.get(info.get("input-node-id"), {}).get("node.name")
                if isinstance(target, str):
                    targets.add(target)
        return targets

    def card_profile(self, card: str, profile: str) -> None:
        run_command("pactl", "set-card-profile", card, profile)

    def set_volume(self, sink: str, volume: str | int) -> None:
        value = f"{volume}%" if isinstance(volume, int) else volume
        run_command("pactl", "set-sink-volume", sink, value)

    def restore_volume(self, sink: str, channels: list[int]) -> None:
        run_command("pactl", "set-sink-volume", sink, *(str(value) for value in channels))

    def set_mute(self, sink: str, mute: bool) -> None:
        run_command("pactl", "set-sink-mute", sink, "1" if mute else "0")

    def move_stream(self, index: int, sink: str) -> None:
        run_command("pactl", "move-sink-input", str(index), sink)

    def get_autoswitch(self) -> bool:
        output = run_command("wpctl", "settings", AUTOSWITCH_SETTING)
        value = re.search(r"^\s*Value:\s*(true|false)\b", output, re.MULTILINE | re.IGNORECASE)
        if value is None:
            raise RuntimeError("Could not read WirePlumber's Bluetooth profile switching setting.")
        return value.group(1).lower() == "true"

    def set_autoswitch(self, value: bool) -> None:
        run_command("wpctl", "settings", AUTOSWITCH_SETTING, "true" if value else "false")

    def doctor(self) -> list[str]:
        """Report installed versions, service status and Bluetooth capabilities."""
        lines: list[str] = []
        commands = [
            ("PipeWire version", ("pipewire", "--version")),
            ("WirePlumber version", ("wireplumber", "--version")),
            ("PulseAudio client version", ("pactl", "--version")),
            ("BlueZ version", ("bluetoothctl", "--version")),
            ("PipeWire and WirePlumber graph", ("wpctl", "status")),
            ("PulseAudio server", ("pactl", "info")),
            ("Bluetooth adapters", ("bluetoothctl", "list")),
            ("Bluetooth controller details", ("bluetoothctl", "show")),
            ("Bluetooth radio block state", ("rfkill", "list", "bluetooth")),
            ("Controller LE capabilities", ("btmgmt", "info")),
        ]
        for label, command in commands:
            try:
                output = run_command(*command)
                lines.append(f"{label}:\n{output or 'No information reported.'}")
            except RuntimeError as error:
                lines.append(f"{label}: {error}")
        lc3 = Path("/usr/lib/spa-0.2/bluez5/libspa-codec-bluez5-lc3.so").is_file()
        lines.append(f"PipeWire LC3 codec installed: {'yes' if lc3 else 'not found'}")
        lines.append("Auracast broadcast support: unverified. LC3 alone does not establish support.")
        try:
            devices = self.list_devices()
            lines.append(f"Available physical audio outputs: {len(devices)}")
        except RuntimeError as error:
            lines.append(f"Audio output check: {error}")
        return lines

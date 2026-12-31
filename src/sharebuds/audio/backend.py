"""Read and change PipeWire audio settings using the installed command tools."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from ..models import Device
from .process import APPLICATION_ID, COMBINED_SINK, COMBINE_OUTPUT_PREFIX, DELAY_SINK_PREFIX, DELAY_OUTPUT_PREFIX

AUTOSWITCH_SETTING = "bluetooth.autoswitch-to-headset-profile"
CONFIGURED_DEFAULT = "default.configured.audio.sink"
MAC_PATTERN = re.compile(r"([0-9a-f]{2}(?:[:_][0-9a-f]{2}){5})", re.IGNORECASE)
DELAY_CONTROLS = ("dl:Delay (s)", "dr:Delay (s)")


def run_command(*args: str, timeout: float = 10) -> str:
    """Run a system command with a timeout and readable failures."""
    try:
        result = subprocess.run(
            list(args), capture_output=True, text=True, timeout=timeout,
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


def delay_values(output: str) -> dict[str, float]:
    """Read the named float controls reported by pw-cli enum-params Props."""
    values = {}
    for name in DELAY_CONTROLS:
        pattern = rf'^\s*String "{re.escape(name)}"\s*\n\s*Float\s+(\S+)\s*$'
        match = re.search(pattern, output, flags=re.MULTILINE)
        if match:
            try:
                values[name] = float(match.group(1))
            except ValueError:
                continue
    return values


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

    def __init__(self) -> None:
        self._delay_nodes: dict[str, tuple[int, Any]] = {}

    def list_sinks(self) -> list[dict[str, Any]]:
        return json_list(run_command("pactl", "--format=json", "list", "sinks"), "pactl list sinks")

    def list_streams(self) -> list[dict[str, Any]]:
        return json_list(run_command("pactl", "--format=json", "list", "sink-inputs"), "pactl list sink-inputs")

    def list_cards(self) -> list[dict[str, Any]]:
        return json_list(run_command("pactl", "--format=json", "list", "cards"), "pactl list cards")

    def list_devices(self) -> list[Device]:
        sinks = self.list_sinks()
        cards: dict[str, dict[str, Any]] = {}
        for card in self.list_cards():
            index = card.get("index")
            if index is not None:
                cards[str(index)] = card
            card_name = card.get("name")
            if isinstance(card_name, str):
                cards[card_name] = card
                if card_name.startswith("bluez_card.") or properties(card).get("device.api") == "bluez5":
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
            if (entry.get("props") or {}).get("metadata.name") != "default":
                continue
            for metadata in entry.get("metadata", []):
                if metadata.get("subject") != 0 or metadata.get("key") != CONFIGURED_DEFAULT:
                    continue
                value = metadata.get("value")
                if value is None:
                    return None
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

    def _graph(self) -> list[dict[str, Any]]:
        return json_list(run_command("pw-dump", "--no-colors"), "pw-dump")

    def _nodes(self, graph: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        return {
            entry["id"]: (entry.get("info") or {}).get("props") or {}
            for entry in graph if entry.get("type") == "PipeWire:Interface:Node"
        }

    def _linked_targets(self, graph: list[dict[str, Any]], nodes: dict[int, dict[str, Any]],
                        branches: set[int]) -> set[str]:
        targets: set[str] = set()
        for entry in graph:
            if entry.get("type") != "PipeWire:Interface:Link":
                continue
            info = entry.get("info") or {}
            if info.get("state") in ("error", "unlinked"):
                continue
            if info.get("output-node-id") in branches:
                target = nodes.get(info.get("input-node-id"), {}).get("node.name")
                if isinstance(target, str):
                    targets.add(target)
        return targets

    def combined_targets(self) -> set[str]:
        """Identify the combine stream targets, excluding delay output branches."""
        graph = self._graph()
        nodes = self._nodes(graph)
        combined = next((props for props in nodes.values() if props.get("node.name") == COMBINED_SINK), {})
        group = combined.get("node.group")
        branches = {
            node_id for node_id, props in nodes.items()
            if props.get("sharebuds.role") == "combine-output"
            or str(props.get("node.name", "")).startswith(COMBINE_OUTPUT_PREFIX)
            or (props.get("application.id") == APPLICATION_ID
                and props.get("media.name") == "ShareBuds combine output")
            or (group and props.get("node.group") == group and props.get("node.name") != COMBINED_SINK)
        }
        return self._linked_targets(graph, nodes, branches)

    def node_targets(self, output_name: str) -> set[str]:
        """Identify the sinks connected to one exact delay output node."""
        graph = self._graph()
        nodes = self._nodes(graph)
        branches = {node_id for node_id, props in nodes.items() if props.get("node.name") == output_name}
        return self._linked_targets(graph, nodes, branches)

    def _discover_delay_node(self, node_name: str) -> tuple[int, Any]:
        nodes = self._nodes(self._graph())
        output_name = DELAY_OUTPUT_PREFIX + node_name.removeprefix(DELAY_SINK_PREFIX)
        candidates = [node_id for name in (node_name, output_name)
                      for node_id, props in nodes.items() if props.get("node.name") == name]
        if not candidates:
            raise RuntimeError(f"Delay sink {node_name} is unavailable. Start sharing first.")

        # Discover the controls on the filter's own streams before writing.
        # The PipeWire Props parameter contains an alternating string/float struct.
        for candidate in candidates:
            output = run_command("pw-cli", "enum-params", str(candidate), "Props")
            if set(delay_values(output)) == set(DELAY_CONTROLS):
                serial = nodes[candidate].get("object.serial")
                return candidate, serial
        raise RuntimeError(f"The filter did not expose stereo delay controls. Inspect pw-cli enum-params {candidates[0]} Props.")

    def _apply_delay(self, node_id: int, delay_ms: int) -> None:
        seconds = delay_ms / 1000.0
        values = [control for name in DELAY_CONTROLS for control in (name, seconds)]
        payload = json.dumps({"params": values})
        run_command("pw-cli", "set-param", str(node_id), "Props", payload)
        for _ in range(5):
            actual = delay_values(run_command("pw-cli", "enum-params", str(node_id), "Props"))
            if set(actual) == set(DELAY_CONTROLS) and all(math.isclose(value, seconds, abs_tol=0.000001) for value in actual.values()):
                return
            time.sleep(0.05)
        raise RuntimeError(f"PipeWire did not confirm a {delay_ms} ms delay on both channels. Inspect pw-cli enum-params {node_id} Props.")

    def _cached_delay_matches(self, node_id: int, node_name: str, serial: Any) -> bool:
        output_name = DELAY_OUTPUT_PREFIX + node_name.removeprefix(DELAY_SINK_PREFIX)
        try:
            data = json.loads(run_command("pw-dump", "--no-colors", str(node_id)))
        except (RuntimeError, json.JSONDecodeError):
            return False
        if not isinstance(data, list):
            return False
        for entry in data:
            if entry.get("id") != node_id or entry.get("type") != "PipeWire:Interface:Node":
                continue
            props = (entry.get("info") or {}).get("props") or {}
            return (
                props.get("object.serial") == serial
                and props.get("node.name") in (node_name, output_name)
            )
        return False

    def set_delay(self, node_name: str, delay_ms: int) -> None:
        """Update both live filter channels and confirm the reported values."""
        if type(delay_ms) is not int or not 0 <= delay_ms <= 500:
            raise RuntimeError("Delay must be a whole number from 0 to 500 ms.")
        if not node_name.startswith(DELAY_SINK_PREFIX):
            raise RuntimeError("Delay can only be changed on a ShareBuds delay sink.")
        cached = self._delay_nodes.get(node_name)
        if cached is not None:
            node_id, serial = cached
            if self._cached_delay_matches(node_id, node_name, serial):
                try:
                    self._apply_delay(node_id, delay_ms)
                    return
                except RuntimeError:
                    pass
            self._delay_nodes.pop(node_name, None)
        node_id, serial = self._discover_delay_node(node_name)
        self._apply_delay(node_id, delay_ms)
        self._delay_nodes[node_name] = (node_id, serial)

    def play_calibration_click(self, wav_path: Path) -> None:
        """Play a calibration WAV only through the active combined sink."""
        stream_props = {
            "node.dont-fallback": True,
            "node.dont-reconnect": True,
            "node.dont-move": True,
            "state.restore-target": False,
            "application.name": "ShareBuds calibration",
        }
        run_command("pw-cat", "--playback", f"--target={COMBINED_SINK}", "--properties", json.dumps(stream_props), str(wav_path))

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

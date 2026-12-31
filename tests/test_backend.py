"""Exercise backend parsing and command construction without a live audio graph."""

import json

import pytest

from sharebuds.audio import backend
from sharebuds.audio.backend import AudioBackend


def test_lists_only_physical_outputs(monkeypatch):
    sinks = [
        {"name": "auto_null"},
        {"name": "sharebuds_combined"},
        {"name": "sharebuds.delay.test"},
        {"name": "virtual_sink", "properties": {}},
        {"name": "bluez_output.00_11_22_33_44_55.1", "description": "Test buds", "card": 3,
         "properties": {"api.bluez5.codec": "aac"}},
        {"name": "alsa_output.usb-test.analog-stereo", "description": "Test USB", "card": 5},
        {"name": "alsa_output.test.hdmi-stereo", "description": "Test HDMI", "card": 6},
    ]
    cards = [
        {"index": 3, "name": "bluez_card.00_11_22_33_44_55", "active_profile": "a2dp-sink"},
        {"index": 5, "name": "alsa_card.usb-test", "active_profile": "output:analog-stereo"},
        {"index": 6, "name": "alsa_card.test", "active_profile": "output:hdmi-stereo"},
    ]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(sinks if args[-1] == "sinks" else cards))
    devices = {device.kind: device for device in AudioBackend().list_devices()}
    assert set(devices) == {"bluetooth", "usb", "hdmi"}
    assert devices["bluetooth"].id == "00:11:22:33:44:55"
    assert devices["bluetooth"].profile == "a2dp-sink"
    assert devices["bluetooth"].codec == "aac"
    assert devices["usb"].id == "alsa_output.usb-test.analog-stereo"


def test_bluetooth_card_lookup_by_address_when_sink_has_no_card_index(monkeypatch):
    sinks = [
        {"name": "bluez_output.00_11_22_33_44_55.1", "description": "Test buds A",
         "properties": {"api.bluez5.codec": "sbc", "device.id": "31"}},
        {"name": "bluez_output.11_22_33_44_55_66.1", "description": "Test buds B",
         "properties": {"api.bluez5.codec": "aac"}},
    ]
    cards = [
        {"index": 110, "name": "bluez_card.00_11_22_33_44_55", "active_profile": "a2dp-sink"},
        {"index": 111, "name": "bluez_card.11_22_33_44_55_66", "active_profile": "a2dp-sink-aac"},
    ]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(sinks if args[-1] == "sinks" else cards))
    first, second = AudioBackend().list_devices()
    assert first.card == cards[0]["name"]
    assert first.profile == "a2dp-sink"
    assert second.card == cards[1]["name"]
    assert second.profile == "a2dp-sink-aac"


@pytest.mark.parametrize("value", [{"name": "test_sink"}, '{"name":"test_sink"}'])
def test_configured_default_is_distinct_from_effective_default(monkeypatch, value):
    graph = [{
        "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
        "metadata": [
            {"subject": 0, "key": "default.audio.sink", "value": {"name": "another_sink"}},
            {"subject": 0, "key": "default.configured.audio.sink", "value": value},
        ],
    }]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(graph))
    assert AudioBackend().configured_default() == "test_sink"


def test_restores_exact_channel_volume_and_default(monkeypatch):
    calls = []

    def run(*args):
        calls.append(args)
        return "[]"

    monkeypatch.setattr(backend, "run_command", run)
    audio = AudioBackend()
    audio.restore_volume("test_sink", [1000, 5000])
    audio.set_volume("test_sink", 40)
    audio.set_default_sink(None)
    audio.set_default_sink("missing_sink")
    assert calls[0] == ("pactl", "set-sink-volume", "test_sink", "1000", "5000")
    assert calls[1] == ("pactl", "set-sink-volume", "test_sink", "40%")
    assert calls[2] == ("pw-metadata", "-n", "default", "-d", "0", backend.CONFIGURED_DEFAULT)
    assert calls[-1] == ("pw-metadata", "-n", "default", "0", backend.CONFIGURED_DEFAULT,
                         '{"name": "missing_sink"}', "Spa:String:JSON")


def test_reads_current_autoswitch_not_saved_or_default(monkeypatch):
    monkeypatch.setattr(backend, "run_command", lambda *args: "Default: true\nValue: false\n[Saved: true]")
    assert AudioBackend().get_autoswitch() is False


def test_identifies_our_link_targets(monkeypatch):
    graph = [
        {"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "sharebuds.combine.out", "sharebuds.role": "combine-output"}}},
        {"id": 2, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "sharebuds.delay.test"}}},
        {"id": 3, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 1, "input-node-id": 2}},
        {"id": 4, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "sharebuds.out.test", "sharebuds.role": "delay-output", "application.id": backend.APPLICATION_ID, "media.class": "Stream/Output/Audio"}}},
        {"id": 5, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "test_sink"}}},
        {"id": 6, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 4, "input-node-id": 5}},
    ]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(graph))
    assert AudioBackend().combined_targets() == {"sharebuds.delay.test"}
    assert AudioBackend().node_targets("sharebuds.out.test") == {"test_sink"}


def test_combined_targets_can_be_identified_by_module_node_group(monkeypatch):
    graph = [
        {"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "sharebuds_combined", "node.group": "combine-sink-test"}}},
        {"id": 2, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "output.sharebuds_combined_test", "node.group": "combine-sink-test"}}},
        {"id": 3, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "sharebuds.delay.test", "node.group": "filter-chain-test"}}},
        {"id": 4, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 2, "input-node-id": 3}},
    ]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(graph))
    assert AudioBackend().combined_targets() == {"sharebuds.delay.test"}


def test_live_delay_discovers_and_updates_both_controls(monkeypatch):
    graph = [{
        "id": 1, "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": "sharebuds.delay.test", "object.serial": 5}},
    }]
    calls = []
    delay_seconds = 0.0

    def run(*args):
        nonlocal delay_seconds
        calls.append(args)
        if args[0] == "pw-dump":
            return json.dumps(graph)
        if args[1] == "enum-params":
            return f'String "dl:Delay (s)"\nFloat {delay_seconds:.6f}\nString "dr:Delay (s)"\nFloat {delay_seconds:.6f}'
        assert args[1] == "set-param"
        assert json.loads(args[-1]) == {"params": ["dl:Delay (s)", 0.125, "dr:Delay (s)", 0.125]}
        delay_seconds = 0.125
        return ""

    monkeypatch.setattr(backend, "run_command", run)
    AudioBackend().set_delay("sharebuds.delay.test", 125)
    assert calls[1] == ("pw-cli", "enum-params", "1", "Props")
    assert calls[-1] == ("pw-cli", "enum-params", "1", "Props")


def test_delay_refuses_out_of_range_and_unverified_controls(monkeypatch):
    graph = [{"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "sharebuds.delay.test"}}}]

    def run(*args):
        assert "set-param" not in args
        if args[0] == "pw-dump":
            return json.dumps(graph)
        return 'String "dl:Delay (s)"\nFloat 0.0'

    monkeypatch.setattr(backend, "run_command", run)
    with pytest.raises(RuntimeError, match="0 to 500"):
        AudioBackend().set_delay("sharebuds.delay.test", 501)
    with pytest.raises(RuntimeError, match="did not expose stereo delay controls"):
        AudioBackend().set_delay("sharebuds.delay.test", 100)


def test_calibration_targets_only_combined_output(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(backend, "run_command", lambda *args: calls.append(args) or "")
    wav = tmp_path / "click.wav"
    AudioBackend().play_calibration_click(wav)
    command = calls[0]
    assert command[:4] == ("pw-cat", "--playback", "--target=sharebuds_combined", "--properties")
    assert json.loads(command[4])["node.dont-fallback"] is True
    assert command[-1] == str(wav)


def test_live_delay_caches_node_id_and_rediscovers_on_failure(monkeypatch):
    graph = [{
        "id": 1, "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": "sharebuds.delay.test", "object.serial": 5}},
    }]
    calls = []
    delay_seconds = 0.0
    fail_once = False

    def run(*args):
        nonlocal delay_seconds, fail_once
        calls.append(args)
        if args[0] == "pw-dump":
            return json.dumps(graph)
        if args[1] == "enum-params":
            return f'String "dl:Delay (s)"\nFloat {delay_seconds:.6f}\nString "dr:Delay (s)"\nFloat {delay_seconds:.6f}'
        assert args[1] == "set-param"
        if fail_once:
            fail_once = False
            raise RuntimeError("node disappeared")
        delay_seconds = json.loads(args[-1])["params"][1]
        return ""

    monkeypatch.setattr(backend, "run_command", run)
    audio = AudioBackend()
    audio.set_delay("sharebuds.delay.test", 100)
    assert sum(1 for call in calls if call == ("pw-dump", "--no-colors")) == 1

    calls.clear()
    audio.set_delay("sharebuds.delay.test", 200)
    assert sum(1 for call in calls if call == ("pw-dump", "--no-colors")) == 0
    assert calls[0] == ("pw-dump", "--no-colors", "1")

    calls.clear()
    fail_once = True
    audio.set_delay("sharebuds.delay.test", 300)
    assert sum(1 for call in calls if call == ("pw-dump", "--no-colors")) == 1
    assert calls[0] == ("pw-dump", "--no-colors", "1")
    assert calls[-2][:3] == ("pw-cli", "set-param", "1")


def test_live_delay_rediscovers_when_cached_serial_changes(monkeypatch):
    graph = [{
        "id": 1, "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": "sharebuds.delay.test", "object.serial": 5}},
    }]
    calls = []
    delay_seconds = 0.0

    def run(*args):
        nonlocal delay_seconds
        calls.append(args)
        if args[0] == "pw-dump":
            return json.dumps(graph)
        if args[1] == "enum-params":
            return f'String "dl:Delay (s)"\nFloat {delay_seconds:.6f}\nString "dr:Delay (s)"\nFloat {delay_seconds:.6f}'
        assert args[1] == "set-param"
        delay_seconds = json.loads(args[-1])["params"][1]
        return ""

    monkeypatch.setattr(backend, "run_command", run)
    audio = AudioBackend()
    audio.set_delay("sharebuds.delay.test", 100)

    # Simulate PipeWire recycling node ID 1 with a different serial and name.
    calls.clear()
    graph[0] = {
        "id": 1, "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": "other.node", "object.serial": 99}},
    }
    graph.append({
        "id": 7, "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": "sharebuds.delay.test", "object.serial": 100}},
    })
    audio.set_delay("sharebuds.delay.test", 250)
    assert calls[0] == ("pw-dump", "--no-colors", "1")
    assert ("pw-dump", "--no-colors") in calls
    assert calls[-2][:3] == ("pw-cli", "set-param", "7")


def test_configured_default_returns_none_when_value_is_null(monkeypatch):
    graph = [{
        "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
        "metadata": [{"subject": 0, "key": "default.configured.audio.sink", "value": None}],
    }]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(graph))
    assert AudioBackend().configured_default() is None


def test_graph_helpers_handle_null_info_and_missing_card_fields(monkeypatch):
    sinks = [{"name": "alsa_output.test.analog-stereo", "description": "Test", "card": 1}]
    cards = [{"index": 1}]  # missing name
    graph = [
        {"id": 1, "type": "PipeWire:Interface:Node", "info": None},
        {"id": 2, "type": "PipeWire:Interface:Link", "info": None},
        {"id": 3, "type": "PipeWire:Interface:Metadata", "props": None},
    ]
    monkeypatch.setattr(backend, "run_command", lambda *args: json.dumps(
        sinks if args[-1] == "sinks" else cards if args[-1] == "cards" else graph
    ))
    audio = AudioBackend()
    assert len(audio.list_devices()) == 1
    assert audio.combined_targets() == set()

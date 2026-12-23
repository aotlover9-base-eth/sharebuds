import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from sharebuds.audio import _child
from sharebuds.audio.process import (
    APPLICATION_ID, COMBINED_SINK, CombineProcess, DelayProcess,
    combine_config, delay_config, delay_names,
)


def test_combine_config_limits_streams_to_selected_sinks():
    names = ['alsa_output.one', 'bluez_output."quoted"\\name']
    config = json.loads(json.dumps(combine_config(names)))
    args = config["context.modules"][-1]["args"]
    assert args["node.name"] == COMBINED_SINK
    assert args["combine.mode"] == "sink"
    assert args["stream.props"]["node.dont-fallback"] is True
    assert args["stream.props"]["node.dont-move"] is True
    assert args["stream.props"]["node.dont-reconnect"] is True
    assert args["stream.props"]["state.restore-target"] is False
    assert [rule["matches"] for rule in args["stream.rules"]] == [
        [{"media.class": "Audio/Sink", "node.name": name}] for name in names
    ]
    assert [rule["actions"]["create-stream"]["target.object"] for rule in args["stream.rules"]] == names


@pytest.mark.parametrize("names", [["only"], ["same", "same"], ["ok", COMBINED_SINK],
                                  ["ok", "sharebuds.out.0"], ["ok", "bad\x00name"]])
def test_reject_invalid_or_self_referential_names(names):
    with pytest.raises(ValueError):
        combine_config(names)


def test_rule_special_prefixes_remain_literal():
    args = combine_config(["~a.b", "!c[d]"])["context.modules"][-1]["args"]
    assert [rule["matches"][0]["node.name"] for rule in args["stream.rules"]] == [
        r"~^~a\.b$", r"~^!c\[d\]$",
    ]


def test_delay_filter_is_stereo_and_links_only_to_physical_sink():
    device_id = "AA:BB:CC:DD:EE:FF"
    target = 'bluez_output."quoted"\\sink'
    sink, output = delay_names(device_id)
    config = delay_config(device_id, target, 125)
    module = config["context.modules"][-1]
    assert module["name"] == "libpipewire-module-filter-chain"
    args = module["args"]
    assert args["filter.graph"]["inputs"] == ["dl:In", "dr:In"]
    assert args["filter.graph"]["outputs"] == ["dl:Out", "dr:Out"]
    for node in args["filter.graph"]["nodes"]:
        assert node["label"] == "delay"
        assert node["config"]["max-delay"] == 1.0
        assert node["control"]["Delay (s)"] == 0.125
    assert args["capture.props"]["node.name"] == sink
    assert args["capture.props"]["sharebuds.role"] == "delay-sink"
    assert args["capture.props"]["media.class"] == "Audio/Sink"
    assert args["playback.props"]["node.name"] == output
    assert args["playback.props"]["target.object"] == target
    for property_name in ("node.dont-fallback", "node.dont-move", "node.dont-reconnect"):
        assert args["playback.props"][property_name] is True
    assert args["playback.props"]["state.restore-target"] is False
    assert device_id not in sink and device_id not in output


def test_combine_delay_mode_matches_only_owned_delay_sinks():
    names = [delay_names("first")[0], delay_names("second")[0]]
    args = combine_config(names, delay_mode=True, latency_compensate=False)["context.modules"][-1]["args"]
    assert args["combine.latency-compensate"] is False
    assert args["stream.props"]["sharebuds.role"] == "combine-output"
    assert args["stream.rules"] == [{
        "matches": [{
            "media.class": "Audio/Sink", "node.name": "~^sharebuds[.]delay[.].*$",
            "application.id": APPLICATION_ID, "sharebuds.role": "delay-sink",
        }],
        "actions": {"create-stream": {}},
    }]


@pytest.mark.parametrize("delay", [-1, 501, True, 12.5])
def test_delay_range(delay):
    with pytest.raises(ValueError):
        delay_config("device", "speaker", delay)


def test_delay_cannot_target_a_virtual_sharebuds_node():
    with pytest.raises(ValueError):
        delay_config("device", COMBINED_SINK, 0)
    with pytest.raises(ValueError):
        delay_config("device", delay_names("other")[0], 0)


def test_delay_process_names_are_stable(tmp_path):
    first = DelayProcess(tmp_path, "device", "speaker", 0)
    second = DelayProcess(tmp_path, "device", "speaker.2", 200)
    assert first.sink_name == second.sink_name
    assert first.output_name == second.output_name


def test_start_failure_removes_only_owned_file(tmp_path, monkeypatch):
    unrelated = tmp_path / "unrelated.conf"
    unrelated.write_text("keep me")

    def fail(*args, **kwargs):
        raise OSError("injected launch failure")

    monkeypatch.setattr(subprocess, "Popen", fail)
    process = CombineProcess(tmp_path, ["speaker", "hdmi"])
    with pytest.raises(OSError, match="injected"):
        process.start()
    process.stop()
    assert list(tmp_path.iterdir()) == [unrelated]


def test_run_and_stop_fake_pipewire(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    executable = fake_bin / "pipewire"
    executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_bin))

    runtime = tmp_path / "runtime"
    process = CombineProcess(runtime, ["speaker", "hdmi"])
    try:
        process.start()
        assert process.running()
        assert len(list(runtime.glob("combine-*.conf"))) == 1
    finally:
        process.stop()
    process.stop()
    assert not process.running()
    assert list(runtime.iterdir()) == []


def test_child_refuses_wrong_parent(tmp_path, monkeypatch):
    # No executable named pipewire is available via this PATH. This test
    # checks that the launcher exits before attempting to execute anything.
    monkeypatch.setenv("PATH", str(tmp_path))
    result = subprocess.run(
        [sys.executable, str(Path(_child.__file__)), str(os.getpid() + 1), "unused"],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode != 0
    assert "parent exited" in result.stderr

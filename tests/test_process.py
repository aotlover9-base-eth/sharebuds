import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from sharebuds.audio import _child
from sharebuds.audio.process import COMBINED_SINK, CombineProcess, combine_config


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

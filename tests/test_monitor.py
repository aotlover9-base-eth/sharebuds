"""Fake graph events and subprocesses; never connect to the real audio graph."""

import json
import subprocess
import sys
import threading

import pytest

from sharebuds.audio import monitor
from sharebuds.audio.monitor import DeviceChanges, DeviceMonitor, DumpParser


def sink(object_id=1, name="bluez_output.00_11_22_33_44_55.1", **extra):
    return {
        "id": object_id,
        "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": name, "media.class": "Audio/Sink", **extra}},
    }


def test_parser_handles_split_utf8_multiple_arrays_and_brackets_in_strings():
    first = [{"id": 1, "name": 'Büds ["test"]'}]
    second = [{"id": 2, "info": None}]
    data = (json.dumps(first, ensure_ascii=False) + "\n" + json.dumps(second)).encode("utf-8")
    parser = DumpParser()
    arrays = []
    for byte in data:
        arrays.extend(parser.feed(bytes([byte])))
    parser.finish()
    assert arrays == [first, second]


def test_parser_rejects_unexpected_or_truncated_json():
    with pytest.raises(RuntimeError, match="Unexpected JSON"):
        DumpParser().feed(b'{"id": 1}')
    parser = DumpParser()
    assert parser.feed(b'[{"id":') == []
    with pytest.raises(RuntimeError, match="ended during a JSON update"):
        parser.finish()


def test_physical_device_changes_ignore_virtual_nodes_and_graph_churn():
    changes = DeviceChanges()
    assert changes.update([sink()])
    assert not changes.update([sink()])
    assert not changes.update([sink(2, "sharebuds.delay.test"), sink(3, "auto_null")])
    assert not changes.update([{"id": 8, "type": "PipeWire:Interface:Link", "info": {}}])
    assert not changes.update([{"id": 1, "type": "PipeWire:Interface:Node", "info": {"state": "running"}}])
    assert changes.update([{"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {"api.bluez5.codec": "aac"}}}])
    assert changes.update([{"id": 1, "info": None}])
    assert not changes.update([{"id": 1, "info": None}])


def test_card_profile_changes_are_detected():
    changes = DeviceChanges()
    card = {"id": 9, "type": "PipeWire:Interface:Device",
            "info": {"props": {"device.api": "bluez5", "device.name": "bluez_card.00_11_22_33_44_55"},
                     "params": {"Profile": [{"name": "headset-head-unit"}]}}}
    assert changes.update([card])
    profile = {"id": 9, "type": "PipeWire:Interface:Device",
               "info": {"params": {"Profile": [{"name": "a2dp-sink"}]}}}
    assert changes.update([profile])
    assert not changes.update([profile])
    assert changes.update([{"id": 9}])


def test_monitor_debounces_changes_and_reaps_its_child(monkeypatch):
    real_popen = subprocess.Popen
    changes = []
    errors = []
    refreshed = threading.Event()
    created = []
    payload = json.dumps([sink()]) + "\n" + json.dumps([sink(2, "alsa_output.test.analog-stereo")]) + "\n"

    def fake_popen(command, **kwargs):
        assert str(command[1]).endswith("monitor.py")
        process = real_popen([sys.executable, "-c", "import sys,time; print(sys.argv[1], flush=True); time.sleep(30)", payload], **kwargs)
        created.append(process)
        return process

    def changed():
        changes.append(threading.current_thread().name)
        if len(changes) >= 2:
            refreshed.set()

    monkeypatch.setattr(monitor.subprocess, "Popen", fake_popen)
    watcher = DeviceMonitor(changed, errors.append)
    try:
        watcher.start()
        assert refreshed.wait(timeout=3)
    finally:
        watcher.stop()
    assert changes == ["sharebuds-device-monitor", "sharebuds-device-monitor"]
    assert not errors
    assert len(created) == 1 and created[0].poll() is not None


def test_monitor_trailing_debounce_coalesces_burst(monkeypatch):
    real_popen = subprocess.Popen
    changes = []
    errors = []
    done = threading.Event()
    script = (
        "import json, sys, time\n"
        "for i in range(4):\n"
        "    print(json.dumps([{'id': i + 1, 'type': 'PipeWire:Interface:Node', "
        "'info': {'props': {'node.name': f'alsa_output.test{i}.analog-stereo', 'media.class': 'Audio/Sink'}}}]), flush=True)\n"
        "    time.sleep(0.06)\n"
        "time.sleep(30)\n"
    )

    def fake_popen(command, **kwargs):
        return real_popen([sys.executable, "-c", script], **kwargs)

    def changed():
        changes.append(threading.current_thread().name)
        if len(changes) >= 2:
            done.set()

    monkeypatch.setattr(monitor.subprocess, "Popen", fake_popen)
    watcher = DeviceMonitor(changed, errors.append)
    try:
        watcher.start()
        assert done.wait(timeout=3)
        # Allow a moment to confirm no extra refresh fires from the burst.
        threading.Event().wait(0.25)
    finally:
        watcher.stop()
    assert len(changes) == 2
    assert not errors

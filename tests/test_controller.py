import threading
from copy import deepcopy

import pytest

from sharebuds.config import Paths, load_settings
from sharebuds.controller import ShareController, State
from sharebuds.models import Device
from sharebuds.recovery import save_journal, session_lock


class FakeAudio:
    """Model two separate sinks and one existing playback stream."""

    def __init__(self, stop_requested):
        self.stop_requested = stop_requested
        self.sinks = [self.sink(1, "speaker"), self.sink(2, "hdmi")]
        self.streams = [{"index": 10, "sink": 1, "properties": {"object.serial": "100"}}]
        self.default = "speaker"
        self.fail_move = False
        self.auto_stop = True
        self.delays = {}

    @staticmethod
    def sink(index, name):
        return {"index": index, "name": name, "mute": False,
                "volume": {"left": {"value": 50000}, "right": {"value": 45000}}}

    def list_devices(self):
        return [Device("speaker", "Speaker", "speaker", "wired"),
                Device("hdmi", "HDMI", "hdmi", "hdmi")]

    def list_sinks(self):
        return deepcopy(self.sinks)

    def list_streams(self):
        return deepcopy(self.streams)

    def list_cards(self):
        return []

    def combined_targets(self):
        return {"sharebuds.delay.speaker", "sharebuds.delay.hdmi"}

    def node_targets(self, output_name):
        return {output_name.removeprefix("sharebuds.out.")}

    def set_delay(self, sink_name, delay_ms):
        self.delays[sink_name] = delay_ms

    def default_sink(self):
        return self.default

    def configured_default(self):
        return self.default

    def set_default_sink(self, name):
        self.default = name
        if name == "sharebuds_combined" and self.auto_stop:
            self.stop_requested.set()

    def set_volume(self, name, volume):
        self.restore_volume(name, [volume * 65536 // 100] * 2)

    def restore_volume(self, name, channels):
        sink = next(sink for sink in self.sinks if sink["name"] == name)
        for channel, value in zip(sink["volume"].values(), channels):
            channel["value"] = value

    def set_mute(self, name, mute):
        next(sink for sink in self.sinks if sink["name"] == name)["mute"] = mute

    def move_stream(self, index, name):
        if self.fail_move and name == "sharebuds_combined":
            raise RuntimeError("injected stream move error")
        target = next(sink["index"] for sink in self.sinks if sink["name"] == name)
        next(stream for stream in self.streams if stream["index"] == index)["sink"] = target


@pytest.fixture
def session(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "config/config.json", tmp_path / "state/state.json",
                  tmp_path / "runtime", tmp_path / "state/app.log")
    event = threading.Event()
    backend = FakeAudio(event)

    class FakeProcess:
        def __init__(self, runtime_dir, names, *, delay_mode):
            assert names == ["sharebuds.delay.speaker", "sharebuds.delay.hdmi"]
            assert delay_mode
            self.active = False

        def start(self):
            backend.sinks.append(backend.sink(3, "sharebuds_combined"))
            self.active = True

        def running(self):
            return self.active

        def stop(self):
            backend.sinks = [sink for sink in backend.sinks if sink["name"] != "sharebuds_combined"]
            self.active = False

    class FakeDelayProcess:
        def __init__(self, runtime_dir, device_id, target_name, delay_ms):
            self.sink_name = f"sharebuds.delay.{device_id}"
            self.output_name = f"sharebuds.out.{device_id}"
            self.active = False
            self.index = 4 + len(backend.delays)
            backend.delays[self.sink_name] = delay_ms

        def start(self):
            backend.sinks.append(backend.sink(self.index, self.sink_name))
            self.active = True

        def running(self):
            return self.active

        def stop(self):
            backend.sinks = [sink for sink in backend.sinks if sink["name"] != self.sink_name]
            self.active = False

    class FakeControlServer:
        def __init__(self, path, on_delay):
            self.on_delay = on_delay

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr("sharebuds.controller.CombineProcess", FakeProcess)
    monkeypatch.setattr("sharebuds.controller.DelayProcess", FakeDelayProcess)
    monkeypatch.setattr("sharebuds.controller.ControlServer", FakeControlServer)
    return ShareController(backend, paths), backend, paths, event


def test_share_restores_audio_and_saves_preferences(session):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    controller.share(["speaker", "hdmi"], event)
    assert audio.list_sinks() == before
    assert audio.default_sink() == "speaker"
    assert audio.streams[0]["sink"] == 1
    assert controller.state is State.IDLE
    assert not paths.state_file.exists()
    assert load_settings(paths.config_file)["devices"]["speaker"]["volume"] == 40


def test_failed_stream_move_rolls_back(session):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    audio.fail_move = True
    with pytest.raises(RuntimeError, match="injected stream move error"):
        controller.share(["speaker", "hdmi"], event)
    assert audio.default_sink() == "speaker"
    assert audio.list_sinks() == before
    assert not paths.state_file.exists()
    assert controller.state is State.ERROR


def test_unexpected_graph_target_rolls_back(session, monkeypatch):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    monkeypatch.setattr(audio, "combined_targets", lambda: {"sharebuds.delay.speaker", "sharebuds_combined"})
    with pytest.raises(RuntimeError, match="Unsafe ShareBuds audio link"):
        controller.share(["speaker", "hdmi"], event)
    assert audio.default_sink() == "speaker"
    assert audio.list_sinks() == before
    assert not paths.state_file.exists()


def test_unexpected_delay_filter_target_rolls_back(session, monkeypatch):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    monkeypatch.setattr(audio, "node_targets", lambda name: {"sharebuds_combined"})
    with pytest.raises(RuntimeError, match="Unsafe delay filter link"):
        controller.share(["speaker", "hdmi"], event)
    assert audio.default_sink() == "speaker"
    assert audio.list_sinks() == before
    assert not paths.state_file.exists()


def test_live_controls_update_selected_outputs_and_persist_preferences(session):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    audio.auto_stop = False
    ready = threading.Event()
    transitions = []
    errors = []

    def on_state(state):
        transitions.append(state)
        if state is State.SHARING:
            ready.set()

    controller = ShareController(audio, paths, on_state=on_state)

    def share():
        try:
            controller.share(["speaker", "hdmi"], event)
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=share, daemon=True)
    worker.start()
    try:
        assert ready.wait(timeout=3), errors
        controller.set_delay("speaker", 240)
        controller.set_volume("speaker", 67)
        controller.set_mute("hdmi", True)
        controller.set_master_volume(23)
        assert audio.delays["sharebuds.delay.speaker"] == 240
        assert audio.delays["sharebuds.delay.hdmi"] == 0
        sinks = {sink["name"]: sink for sink in audio.list_sinks()}
        assert sinks["speaker"]["volume"]["left"]["value"] == 67 * 65536 // 100
        assert sinks["hdmi"]["mute"] is True
        assert sinks["sharebuds_combined"]["volume"]["left"]["value"] == 23 * 65536 // 100
        assert sinks["hdmi"]["volume"]["left"]["value"] == 40 * 65536 // 100
        with pytest.raises(RuntimeError, match="not selected"):
            controller.set_delay("unselected", 100)
        with pytest.raises(RuntimeError, match="between"):
            controller.set_delay("speaker", 501)
        with pytest.raises(RuntimeError, match="between"):
            controller.set_volume("speaker", 101)
    finally:
        event.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert not errors
    assert audio.list_sinks() == before
    preferences = load_settings(paths.config_file)["devices"]
    assert preferences["speaker"] == {"delay_ms": 240, "volume": 67}
    assert transitions == [State.STARTING, State.SHARING, State.STOPPING, State.IDLE]


def test_idle_preference_changes_do_not_change_audio(session):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    controller.set_preference("speaker", volume=75, delay_ms=150)
    controller.set_preference("speaker", volume=32)
    assert audio.list_sinks() == before
    assert load_settings(paths.config_file)["devices"]["speaker"] == {"volume": 32, "delay_ms": 150}
    with pytest.raises(RuntimeError, match="not sharing"):
        controller.set_volume("speaker", 50)
    with pytest.raises(RuntimeError, match="not sharing"):
        controller.set_mute("speaker", True)
    with pytest.raises(RuntimeError, match="not sharing"):
        controller.set_master_volume(50)


def test_invalid_selection_never_changes_audio(session):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    with pytest.raises(RuntimeError, match="distinct outputs"):
        controller.share(["speaker", "speaker"], event)
    assert audio.list_sinks() == before
    assert not paths.state_file.exists()


def test_recover_interrupted_session(session):
    controller, audio, paths, event = session
    before = audio.list_sinks()
    journal, _ = controller._snapshot(audio.list_devices())
    save_journal(paths, journal)
    audio.set_volume("speaker", 40)
    audio.set_volume("hdmi", 40)
    audio.set_default_sink("hdmi")
    audio.move_stream(10, "hdmi")
    assert controller.restore()
    assert audio.list_sinks() == before
    assert audio.default_sink() == "speaker"
    assert audio.streams[0]["sink"] == 1
    assert not paths.state_file.exists()
    assert not controller.restore()


def test_session_lock_excludes_second_controller(session):
    controller, audio, paths, event = session
    with session_lock(paths):
        with pytest.raises(RuntimeError, match="already running"):
            controller.restore()


def test_restore_failure_notifies_observer(session, monkeypatch):
    _, audio, paths, _ = session
    transitions = []
    controller = ShareController(audio, paths, on_state=transitions.append)

    def fail(*args):
        raise RuntimeError("injected restoration failure")

    monkeypatch.setattr("sharebuds.controller.recover", fail)
    with pytest.raises(RuntimeError, match="injected restoration failure"):
        controller.restore()
    assert transitions == [State.STOPPING, State.ERROR]


def test_damaged_settings_are_backed_up(tmp_path):
    settings = tmp_path / "config.json"
    settings.write_text("not JSON", encoding="utf-8")
    assert load_settings(settings) == {"devices": {}, "groups": {}}
    assert not settings.exists()
    assert settings.with_suffix(".json.damaged").read_text(encoding="utf-8") == "not JSON"


def test_recover_skips_profile_poll_when_no_profile_changed(tmp_path):
    from sharebuds.recovery import capture_volume, recover

    paths = Paths(tmp_path / "config/config.json", tmp_path / "state/state.json",
                  tmp_path / "runtime", tmp_path / "state/app.log")
    sink_calls = 0

    class MissingSinkBackend:
        def list_sinks(self):
            nonlocal sink_calls
            sink_calls += 1
            return []

        def list_cards(self):
            return []

        def set_default_sink(self, name):
            pass

        def default_sink(self):
            return "speaker"

        def list_streams(self):
            return []

    save_journal(paths, {
        "version": 1,
        "default_sink": "speaker",
        "configured_default": "speaker",
        "volumes": {"missing_sink": {"channels": [30000, 30000], "mute": False}},
        "profiles": {},
        "autoswitch": None,
        "streams": [],
    })
    with pytest.raises(RuntimeError, match="has not been restored"):
        recover(MissingSinkBackend(), paths)
    # Only the initial restore_volumes check and restore_streams check should run.
    assert sink_calls == 2

    with pytest.raises(RuntimeError, match="Cannot read volume"):
        capture_volume({"name": "broken"})
    with pytest.raises(RuntimeError, match="Cannot read volume"):
        capture_volume({"name": "empty", "volume": {}})

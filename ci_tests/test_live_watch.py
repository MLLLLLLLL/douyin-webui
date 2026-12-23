"""Subscription decisions are tested without real rooms or paid ASR requests."""

import json
import threading
import time

import pytest

from services.live_watch import LiveWatchError, LiveWatchManager


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "background operation did not complete"


class Backend:
    def __init__(self):
        self.now = 1000
        self.result = {"state": "offline"}
        self.states = {}
        self.starts = []
        self.stops = []

    def probe(self, _room):
        return self.result

    def start(self, config):
        monitor_id = "m" + str(len(self.starts) + 1)
        self.starts.append(config)
        self.states[monitor_id] = {"status": "running", "chat_status": "connected",
                                   "transcribe_status": "transcribing"}
        return monitor_id

    def stop(self, monitor_id, reason):
        self.stops.append((monitor_id, reason))
        self.states[monitor_id] = {"status": "stopped"}

    def manager(self, path):
        return LiveWatchManager(path, self.probe, self.start, self.stop, self.states.get,
                                clock=lambda: self.now)


def tick(manager, watch_id):
    manager._check_watch(watch_id, manager._generations[watch_id])


def test_two_broadcasts_are_distinct_and_unknown_resets_offline(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    assert watch["interval_seconds"] == 60
    tick(manager, watch["id"])
    assert not backend.starts
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    tick(manager, watch["id"])
    assert len(backend.starts) == 1
    assert manager.list()[0]["chat_status"] == "connected"
    backend.result = {"state": "offline"}
    tick(manager, watch["id"])
    backend.result = {"state": "unknown", "error": "timeout"}
    tick(manager, watch["id"])
    backend.result = {"state": "offline"}
    tick(manager, watch["id"])
    assert not backend.stops
    tick(manager, watch["id"])
    wait_for(lambda: len(backend.stops) == 1 and not manager._closing_ids)
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    assert manager.list()[0]["monitor_id"] == "m2"
    assert backend.starts[1]["previous_monitor_id"] == "m1"
    assert backend.starts[1]["watch_id"] == watch["id"]
    manager.stop()


def test_unknown_backoff_and_live_reset(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "unknown", "error": "HTTP 503"}
    for delay in (60, 120, 240, 300, 300):
        tick(manager, watch["id"])
        entry = manager.list()[0]
        assert entry["next_check_at"] - backend.now == delay
        assert entry["status"] == "error"
        backend.now += delay
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    assert manager.list()[0]["last_error"] == ""
    assert manager.list()[0]["next_check_at"] - backend.now == 60
    manager.stop()


def test_invalid_probe_does_not_stop_an_active_monitor(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    backend.result = {"state": "offline"}
    tick(manager, watch["id"])
    backend.result = None
    tick(manager, watch["id"])
    backend.result = {"state": "offline"}
    tick(manager, watch["id"])
    assert not backend.stops
    manager.stop()


def test_restart_restores_intent_and_marks_interrupted_segment(tmp_path):
    backend = Backend()
    path = tmp_path / "watch.json"
    manager = backend.manager(path)
    active = manager.create({"room_url": "123"})
    paused = manager.create({"room_url": "456"})
    manager.pause(paused["id"])
    backend.result = {"state": "live"}
    tick(manager, active["id"])
    restored = backend.manager(path)
    entries = {entry["id"]: entry for entry in restored.list()}
    assert entries[active["id"]]["monitor_id"] is None
    assert entries[active["id"]]["interrupted_monitor_id"] == "m1"
    assert entries[paused["id"]]["status"] == "paused"
    tick(restored, active["id"])
    assert backend.starts[-1]["restart_interrupted"] is True
    assert backend.starts[-1]["previous_monitor_id"] == "m1"
    manager.stop()
    restored.stop()


def test_bad_file_is_visible_and_never_overwritten(tmp_path):
    path = tmp_path / "watch.json"
    path.write_text("{broken", encoding="utf-8")
    manager = Backend().manager(path)
    assert "读取失败" in manager.health()["last_error"]
    with pytest.raises(LiveWatchError, match="读取失败"):
        manager.create({"room_url": "123"})
    assert path.read_text(encoding="utf-8") == "{broken"


def test_atomic_save_failure_rolls_back_pause(tmp_path, monkeypatch):
    backend = Backend()
    path = tmp_path / "watch.json"
    manager = backend.manager(path)
    watch = manager.create({"room_url": "123"})
    original = path.read_bytes()
    def fail_replace(*_args):
        raise OSError("disk unavailable")
    monkeypatch.setattr("services.live_watch.os.replace", fail_replace)
    with pytest.raises(LiveWatchError, match="保存失败"):
        manager.pause(watch["id"])
    assert manager.list()[0]["enabled"] is True
    assert path.read_bytes() == original
    assert "保存失败" in manager.health()["last_error"]
    assert "disk unavailable" not in manager.health()["last_error"]
    assert not list(tmp_path.glob("*.tmp"))


def test_start_is_closed_when_record_cannot_be_persisted(tmp_path, monkeypatch):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    def fail_replace(*_args):
        raise OSError("disk unavailable")
    monkeypatch.setattr("services.live_watch.os.replace", fail_replace)
    tick(manager, watch["id"])
    wait_for(lambda: backend.stops)
    assert backend.stops == [("m1", "watch_persist_failed")]
    tick(manager, watch["id"])
    assert len(backend.starts) == 1
    assert manager.health()["last_error"]
    manager.stop()


@pytest.mark.parametrize("operation", ["pause", "delete"])
def test_probe_result_cannot_revive_paused_or_deleted_watch(tmp_path, operation):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    entered = threading.Event()
    release = threading.Event()
    def probe(_room):
        entered.set()
        assert release.wait(3)
        return {"state": "live"}
    manager.probe = probe
    manager.start()
    try:
        assert entered.wait(3)
        getattr(manager, operation)(watch["id"])
        if operation == "delete":
            with pytest.raises(LiveWatchError, match="已有"):
                manager.create({"room_url": "123"})
        release.set()
        wait_for(lambda: not manager._workers)
        assert not backend.starts
    finally:
        release.set()
        manager.stop()


def test_pause_during_start_closes_late_monitor(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    entered = threading.Event()
    release = threading.Event()
    def start(config):
        monitor_id = backend.start(config)
        entered.set()
        assert release.wait(3)
        return monitor_id
    manager.start_monitor = start
    manager.start()
    try:
        assert entered.wait(3)
        manager.pause(watch["id"])
        release.set()
        wait_for(lambda: backend.stops)
        assert backend.stops == [("m1", "watch_cancelled")]
        assert manager.list()[0]["status"] == "paused"
    finally:
        release.set()
        manager.stop()


def test_slow_close_does_not_block_other_rooms_or_duplicate_close(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    first = manager.create({"room_url": "123"})
    second = manager.create({"room_url": "456"})
    backend.result = {"state": "live"}
    tick(manager, first["id"])
    entered = threading.Event()
    release = threading.Event()
    def close(monitor_id, reason):
        entered.set()
        assert release.wait(3)
        backend.stop(monitor_id, reason)
    manager.stop_monitor = close
    backend.result = {"state": "offline"}
    tick(manager, first["id"])
    tick(manager, first["id"])
    try:
        assert entered.wait(3)
        tick(manager, first["id"])
        assert manager.list()[0]["status"] == "closing"
        backend.result = {"state": "live"}
        tick(manager, second["id"])
        assert len(backend.starts) == 2
        release.set()
        wait_for(lambda: backend.stops)
        assert backend.stops == [("m1", "offline")]
    finally:
        release.set()
        manager.stop()


def test_shutdown_waits_for_inflight_start_before_returning(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    def start(config):
        monitor_id = backend.start(config)
        entered.set()
        assert release.wait(3)
        return monitor_id
    manager.start_monitor = start
    manager.start()
    assert entered.wait(3)
    def shutdown():
        manager.stop()
        completed.set()
    closer = threading.Thread(target=shutdown)
    closer.start()
    try:
        wait_for(lambda: manager._stopping)
        assert not completed.is_set()
        with pytest.raises(LiveWatchError, match="正在关闭"):
            manager.create({"room_url": "456"})
        release.set()
        assert completed.wait(3)
        assert backend.stops == [("m1", "watch_cancelled")]
        assert json.loads(manager.path.read_text(encoding="utf-8"))["watches"][0]["enabled"] is True
    finally:
        release.set()
        closer.join(3)


def test_validation_and_room_alias_deduplication(tmp_path):
    manager = Backend().manager(tmp_path / "watch.json")
    manager.create({"room_url": "123"})
    with pytest.raises(LiveWatchError, match="已有"):
        manager.create({"room_url": "http://live.douyin.com/123/"})
    for config in ({"room_url": "123", "interval_seconds": 59},
                   {"room_url": "123", "interval_seconds": True},
                   {"room_url": "https://example.com/123"},
                   {"room_url": "123", "api_key": "secret"}):
        with pytest.raises(LiveWatchError):
            manager.create(config)


def test_normal_offline_completion_is_not_interrupted_after_restart(tmp_path):
    backend = Backend()
    path = tmp_path / "watch.json"
    manager = backend.manager(path)
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    backend.result = {"state": "offline"}
    tick(manager, watch["id"])
    tick(manager, watch["id"])
    wait_for(lambda: backend.stops and not manager._closing_ids)
    saved = json.loads(path.read_text(encoding="utf-8"))["watches"][0]
    assert saved["last_monitor_id"] == "m1"
    assert saved["active_monitor_id"] is None
    restored = backend.manager(path)
    assert restored.list()[0]["interrupted_monitor_id"] is None
    backend.result = {"state": "live"}
    tick(restored, watch["id"])
    assert backend.starts[-1]["restart_interrupted"] is False
    assert backend.starts[-1]["previous_monitor_id"] == "m1"
    manager.stop()
    restored.stop()


def test_failed_completion_save_blocks_new_session_and_redacts_os_error(tmp_path, monkeypatch):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    def fail_replace(*_args):
        raise OSError("/private/path/credentials.json unavailable")
    monkeypatch.setattr("services.live_watch.os.replace", fail_replace)
    backend.result = {"state": "offline"}
    tick(manager, watch["id"])
    tick(manager, watch["id"])
    wait_for(lambda: backend.stops and not manager._closing_ids)
    assert "private" not in json.dumps(manager.health())
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    assert len(backend.starts) == 1
    assert manager.list()[0]["status"] == "error"
    assert json.loads(manager.path.read_text(encoding="utf-8"))["watches"][0]["active_monitor_id"] == "m1"
    manager.stop()


def test_shutdown_checkpoints_completed_asynchronous_drain(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    backend.states["m1"] = {"status": "stopped"}
    manager.stop()
    restored = backend.manager(manager.path)
    assert restored.list()[0]["last_monitor_id"] == "m1"
    assert restored.list()[0]["interrupted_monitor_id"] is None


def test_manual_stop_pauses_watch_after_registration_before_start_returns(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    manager.create({"room_url": "123"})
    backend.result = {"state": "live"}
    entered = threading.Event()
    release = threading.Event()
    def start(config):
        monitor_id = backend.start(config)
        backend.states[monitor_id]["watch_id"] = config["watch_id"]
        entered.set()
        assert release.wait(3)
        return monitor_id
    manager.start_monitor = start
    manager.start()
    try:
        assert entered.wait(3)
        assert manager.list()[0]["monitor_id"] is None
        assert manager.pause_monitor("m1")["enabled"] is False
        release.set()
        wait_for(lambda: backend.stops and not manager._workers and not manager._closing_ids)
        assert backend.stops == [("m1", "watch_cancelled")]
        assert len(backend.starts) == 1
        assert manager.list()[0]["status"] == "paused"
        saved = json.loads(manager.path.read_text(encoding="utf-8"))["watches"][0]
        assert saved["enabled"] is False
        backend.now += 3600
        manager._wake.set()
        assert len(backend.starts) == 1
    finally:
        release.set()
        manager.stop()


def test_unknown_manual_and_old_monitor_cannot_pause_another_watch(tmp_path):
    backend = Backend()
    manager = backend.manager(tmp_path / "watch.json")
    watch = manager.create({"room_url": "123"})
    backend.states.update({
        "manual": {"status": "running", "watch_id": ""},
        "other": {"status": "running", "watch_id": "missing-watch"},
        "old": {"status": "stopped", "watch_id": watch["id"]},
    })
    for monitor_id in ("unknown", "manual", "other", "old"):
        assert manager.pause_monitor(monitor_id) is None
        assert manager.list()[0]["enabled"] is True
    backend.result = {"state": "live"}
    tick(manager, watch["id"])
    backend.states["old"] = {"status": "running", "watch_id": watch["id"]}
    assert manager.pause_monitor("old") is None
    assert manager.list()[0]["monitor_id"] == "m1"
    assert manager.list()[0]["enabled"] is True
    manager.stop()

"""Watch sessions isolate transport failures and serialize room ownership."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dy_live import server
from dy_live import monitor_lifecycle, monitor_registry


@pytest.fixture
def live_state(monkeypatch, tmp_path):
    for name in ("monitors", "draining", "finalizing_jobs", "finalized_states",
                 "start_reservations", "pending_audio_cleanup"):
        monkeypatch.setattr(monitor_registry, name, {})
    monkeypatch.setattr(monitor_lifecycle, "_save_monitors", Mock())
    monkeypatch.setattr(monitor_registry, "logs_dir", tmp_path)
    monkeypatch.setattr(server, "mark_cloud_audio", Mock())
    return tmp_path


def make_live(monkeypatch, live_state):
    live = server.DouyinLive("123", SimpleNamespace(cookie_str=""), monitor_id="session",
                            watch_id="watch", enable_transcribe=True, asr_engine="cloud",
                            record_dir=str(live_state))
    live._log = Mock()
    monkeypatch.setattr(live, "_heartbeat_sampler", lambda: live._stop_event.wait())
    monkeypatch.setattr(live, "_start_pipeline", lambda: True)
    return live


def start_owner(live):
    owner = threading.Thread(target=live.start_watch_session)
    monitor_registry.monitors["session"] = {"live_obj": live, "thread": owner, "live_id": "123",
                                    "watch_id": "watch", "status": "starting"}
    owner.start()
    return owner


def stop_owner(live, owner):
    live.stop()
    owner.join(3)
    if live._audio_thread is not None:
        live._audio_thread.join(3)
    assert not owner.is_alive() and not live._chat_thread.is_alive()


def test_chat_room_info_failure_does_not_finalize_or_block_audio(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    entered, chat_returned = threading.Event(), threading.Event()
    live.max_room_info_failures = 1
    monkeypatch.setattr(live, "_load_live_room_info", Mock(side_effect=ValueError("timeout")))
    loop = live._start_ws_loop
    def chat():
        try:
            loop()
        finally:
            chat_returned.set()
    monkeypatch.setattr(live, "_start_ws_loop", chat)
    monkeypatch.setattr(live, "_audio_capture", lambda _: (entered.set(), live._audio_stop_event.wait()))
    finalize = Mock()
    monkeypatch.setattr(monitor_lifecycle, "_finalize_monitor", finalize)
    owner = start_owner(live)
    try:
        assert entered.wait(3) and chat_returned.wait(3)
        assert owner.is_alive() and live._audio_thread.is_alive()
        assert live._chat_status == "retrying"
        finalize.assert_not_called()
    finally:
        stop_owner(live, owner)


def test_asr_authentication_failure_keeps_chat_alive(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    chat_ready, voice_failed = threading.Event(), threading.Event()
    def chat():
        live._chat_status = "connected"
        chat_ready.set()
        live._stop_event.wait()
    def audio(_):
        live._on_pipeline_event({"kind": "failed", "index": 0, "start_offset": 0,
            "duration": 20, "error": "invalid key", "code": "authentication_failed",
            "fatal": True, "stats": {"failed_chunks": 1}})
        voice_failed.set()
    monkeypatch.setattr(live, "_start_ws_loop", chat)
    monkeypatch.setattr(live, "_audio_capture", audio)
    monkeypatch.setattr(monitor_lifecycle, "_finalize_monitor", Mock())
    owner = start_owner(live)
    try:
        assert chat_ready.wait(3) and voice_failed.wait(3)
        assert live._asr_diag["fatal_error"] is True
        assert live._audio_stop_event.is_set()
        assert live._chat_thread.is_alive() and owner.is_alive()
        assert live._chat_status == "connected"
        assert not live._start_watch_audio()
    finally:
        stop_owner(live, owner)


def test_recoverable_asr_failure_drains_before_restarting(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    stop_signal = threading.Event()
    live._pipeline = SimpleNamespace(is_alive=lambda: True, _stop_event=stop_signal,
                                    stop=stop_signal.set)
    live._on_pipeline_event({"kind": "failed", "index": 0, "start_offset": 0,
        "duration": 20, "error": "temporary service failure", "code": "recognition_failed",
        "fatal": True, "stats": {"failed_chunks": 3}})
    assert not live._asr_diag["fatal_error"] and stop_signal.is_set()
    assert not live._start_watch_audio()
    assert live._audio_thread is None


def test_audio_restart_keeps_chunk_index_and_includes_gap(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    seen = []
    def audio(_):
        seen.append((live._audio_chunk_index, live._audio_stream_elapsed))
        live._audio_chunk_index = 7
        live._audio_stream_elapsed = 20
    monkeypatch.setattr(live, "_audio_capture", audio)
    monkeypatch.setattr(server.time, "time", lambda: 1000)
    assert live._start_watch_audio()
    live._audio_thread.join(3)
    monkeypatch.setattr(server.time, "time", lambda: 1100)
    assert live._start_watch_audio()
    live._audio_thread.join(3)
    assert seen == [(0, 0), (7, 100)]
    assert live._asr_diag["missing_ranges"] == [{"index": 7, "start_offset": 20,
                                                "duration": 80, "reason": "capture_gap"}]
    live._on_pipeline_event({"kind": "success", "stats": {"successful_chunks": 1}})
    assert live._asr_snapshot()["incomplete"] is True


def test_manual_and_watch_start_race_allocates_only_one_session(monkeypatch, live_state):
    entered, release = threading.Event(), threading.Event()
    builds = []
    def build(*args):
        builds.append(args)
        entered.set()
        assert release.wait(3)
        return "one-session"
    monkeypatch.setattr(monitor_lifecycle, "_add_monitor_reserved", build)
    outcomes = []
    owner = threading.Thread(target=lambda: outcomes.append(server.add_monitor("123")))
    owner.start()
    try:
        assert entered.wait(3)
        with pytest.raises(ValueError, match="正在启动"):
            server.add_monitor("https://live.douyin.com/123", watch_id="watch")
        assert len(builds) == 1
    finally:
        release.set()
        owner.join(3)
    assert outcomes == ["one-session"] and not monitor_registry.start_reservations


def test_unrelated_manual_monitor_is_not_bound_to_watch(monkeypatch, live_state):
    monitor_registry.monitors["manual"] = {"live_id": "123", "thread": SimpleNamespace(is_alive=lambda: True)}
    monkeypatch.setattr(monitor_lifecycle, "_add_monitor_reserved", Mock(side_effect=AssertionError("must not build")))
    assert server.add_monitor("123") == "manual"
    with pytest.raises(ValueError, match="已有任务"):
        server.add_monitor("123", watch_id="watch")


def test_post_pop_finalization_still_reserves_room(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    job = {"id": "session", "live_obj": live, "live_id": "123", "watch_id": "watch",
           "pending": 1, "done": threading.Event()}
    monitor_registry.finalizing_jobs["session"] = job
    monitor_registry.finalized_states["session"] = {"id": "session", "live_id": "123", "watch_id": "watch"}
    assert server.monitor_session_state("session")["status"] == "closing"
    with pytest.raises(ValueError, match="正在收尾"):
        server.add_monitor("123", watch_id="watch")
    server._release_finalizing_work(job)
    assert job["done"].is_set()
    assert server.monitor_session_state("session")["status"] == "stopped"
    monkeypatch.setattr(monitor_lifecycle, "_add_monitor_reserved", lambda *_: "next-session")
    assert server.add_monitor("123", watch_id="watch") == "next-session"


def test_failed_start_releases_reservation(monkeypatch, live_state):
    monkeypatch.setattr(monitor_lifecycle, "_add_monitor_reserved", Mock(side_effect=ValueError("bad config")))
    with pytest.raises(ValueError, match="bad config"):
        server.add_monitor("123", watch_id="watch")
    assert not monitor_registry.start_reservations


def test_finalizer_retains_room_until_chat_child_has_exited(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    release = threading.Event()
    child = threading.Thread(target=release.wait)
    child.start()
    live._chat_thread = child
    monitor_registry.monitors["session"] = {"live_obj": live, "live_id": "123", "watch_id": "watch"}
    def claimed(mid, reason, info):
        monitor_registry.monitors.pop(mid)
        monitor_registry.finalized_states[mid] = {"id": mid, "live_id": "123", "watch_id": "watch"}
    monkeypatch.setattr(monitor_lifecycle, "_finalize_claimed_monitor", claimed)
    try:
        server.stop_monitor_session("session")
        job = monitor_registry.finalizing_jobs["session"]
        assert server.monitor_session_state("session")["status"] == "closing"
        with pytest.raises(ValueError, match="正在收尾"):
            server.add_monitor("123", watch_id="watch")
    finally:
        release.set()
        child.join(3)
    assert job["done"].wait(3)
    assert server.monitor_session_state("session")["status"] == "stopped"


def test_new_watch_uses_current_cookie_without_mutating_manual_auth(monkeypatch, live_state):
    from douyin_get.core import config
    from services.collect import runtime as common_util
    cached = SimpleNamespace(cookie_str="session=old")
    monkeypatch.setattr(common_util, "dy_live_auth", cached)
    monkeypatch.setattr(config, "load_runtime_config", lambda: SimpleNamespace(dy_live_cookies="session=new"))
    monkeypatch.setattr(server.DouyinLive, "start_watch_session", lambda self: self._stop_event.wait())
    mid = server.add_monitor("123", watch_id="watch", output_dir=str(live_state))
    info = monitor_registry.monitors[mid]
    try:
        assert "session=new" in info["live_obj"].auth_.cookie_str
        assert common_util.dy_live_auth is cached and cached.cookie_str == "session=old"
        assert info["session_meta"]["watch_id"] == "watch"
    finally:
        info["live_obj"].stop()
        info["thread"].join(3)


@pytest.mark.parametrize("stop_point", ["room", "detail"])
def test_pending_request_cannot_open_websocket_after_stop(monkeypatch, live_state, stop_point):
    live = make_live(monkeypatch, live_state)
    def room_info():
        if stop_point == "room":
            live.stop()
        return {"room_id": "123", "user_id": "456", "room_status": "2"}
    def detail(coro):
        coro.close()
        live.stop()
        return b""
    monkeypatch.setattr(live, "_load_live_room_info", room_info)
    monkeypatch.setattr(server, "_run_async", detail)
    ws_factory = Mock(side_effect=AssertionError("stopped session must not create websocket"))
    monkeypatch.setattr(server, "WebSocketApp", ws_factory)
    live._start_ws_loop()
    ws_factory.assert_not_called()


def test_late_websocket_open_is_closed_when_session_was_stopped(monkeypatch, live_state):
    live = make_live(monkeypatch, live_state)
    live.stop()
    socket = Mock()
    live.on_open(socket)
    socket.close.assert_called_once()
    assert live._chat_status == "stopped"

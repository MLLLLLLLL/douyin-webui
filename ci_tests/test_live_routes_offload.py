# coding=utf-8
"""T4:直播相关阻塞调用必须在 asyncio.to_thread 中执行,不得占用事件循环线程。

桩函数在被调用时检查 asyncio.get_running_loop():在事件循环线程上会成功(in_loop=True),
在 to_thread 的工作线程上抛 RuntimeError(in_loop=False)。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from api import data as data_api
from utils.auth import require_auth
from web_server import app


async def _allow_auth():
    return True


@pytest.fixture
def client():
    app.dependency_overrides[require_auth] = _allow_auth
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def _loop_probe(seen: dict, return_value=None, *, raise_value_error: bool = False):
    """返回一个桩:记录自己是否在事件循环线程上被调用,然后返回 return_value 或抛 ValueError。"""

    def _probe(*_args, **_kwargs):
        try:
            asyncio.get_running_loop()
            seen["in_loop"] = True
        except RuntimeError:
            seen["in_loop"] = False
        if raise_value_error:
            raise ValueError("probe")
        return return_value

    return _probe


def test_remove_monitor_runs_off_event_loop(client, monkeypatch):
    import dy_live.server as live_server

    seen: dict = {}
    monkeypatch.setattr(live_server, "remove_monitor", _loop_probe(seen, True))

    response = client.delete("/api/live/remove/alpha")

    assert response.status_code == 200
    assert seen["in_loop"] is False


def test_transcript_finalize_runs_off_event_loop(client, monkeypatch):
    import dy_live.server as live_server

    seen: dict = {}
    monkeypatch.setattr(
        live_server, "trigger_final_transcribe",
        _loop_probe(seen, {"monitor_id": "alpha", "status": "finalizing"}),
    )

    response = client.post("/api/live/transcript/alpha/finalize")

    assert response.status_code == 200
    assert seen["in_loop"] is False


def test_history_sessions_runs_off_event_loop(client, monkeypatch):
    import dy_live.server as live_server

    seen: dict = {}
    monkeypatch.setattr(live_server, "list_history_sessions", _loop_probe(seen, []))

    response = client.get("/api/live/history/sessions?q=abc")

    assert response.status_code == 200
    assert seen["in_loop"] is False


def test_paged_logs_runs_off_event_loop(client, monkeypatch):
    import dy_live.server as live_server

    seen: dict = {}
    monkeypatch.setattr(live_server, "get_paged_monitor_logs", _loop_probe(seen, ([], None, False)))

    response = client.get("/api/live/logs?limit=5&monitor_id=alpha")

    assert response.status_code == 200
    assert seen["in_loop"] is False


@pytest.fixture
def stubbed_fetch_env(monkeypatch, tmp_path):
    """fetch-single / fetch-user 走到 CurrentBridge 之前所需的最小桩。"""
    monkeypatch.setattr(data_api, "util_init", lambda: (None, None))
    monkeypatch.setattr(data_api, "resolve_output_dir", lambda *_args, **_kwargs: str(tmp_path))


def test_resolve_short_url_runs_off_event_loop(client, monkeypatch, stubbed_fetch_env):
    from services.collect.bridge import CurrentBridge

    seen: dict = {}
    monkeypatch.setattr(CurrentBridge, "resolve_short_url", _loop_probe(seen, raise_value_error=True))

    response = client.post(
        "/api/data/fetch-single",
        json={"work_url": "https://v.douyin.com/short", "save_media": False, "save_excel": True},
    )

    # 桩抛 ValueError → 路由既有分支 safe_client_error → 400:说明桩确实被调用且路由正常收尾
    assert response.status_code == 400
    assert seen["in_loop"] is False


def test_normalize_user_url_runs_off_event_loop(client, monkeypatch, stubbed_fetch_env):
    from services.collect.bridge import CurrentBridge

    seen: dict = {}
    monkeypatch.setattr(CurrentBridge, "normalize_user_url", _loop_probe(seen, raise_value_error=True))

    response = client.post(
        "/api/data/fetch-user",
        json={"user_url": "https://www.douyin.com/user/sec123", "save_media": False, "save_excel": True},
    )

    assert response.status_code == 400
    assert seen["in_loop"] is False

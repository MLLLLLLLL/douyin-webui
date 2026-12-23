# coding: utf-8
"""路由成功路径回归：旧套件曾因 `import datetime` 后调用 `datetime.now()` 而 500。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import api.live as live_api
from utils.auth import require_auth


async def _allow():
    return True


@pytest.fixture
def client():
    from web_server import app

    app.dependency_overrides[require_auth] = _allow
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_export_comment_thread_success_path(isolated_collect_env):
    from services.collect import database as db_mod
    from web_server import app

    app.dependency_overrides[require_auth] = _allow
    client = TestClient(app)
    try:
        db = db_mod.get_database()
        try:
            db.execute(
                "INSERT OR IGNORE INTO comments (aweme_id, cid, text, create_time, user_nickname) "
                "VALUES (?, ?, ?, ?, ?)",
                ("987654321", "98765432101", "测试导出评论", 1710000000, "测试用户"),
            )
        finally:
            db.close()

        response = client.get("/api/data/export-comment-thread?aweme_id=987654321")
        assert response.status_code == 200
        assert response.headers["content-type"].split(";")[0] == "text/csv"
        assert "测试导出评论" in response.content.decode("utf-8-sig")
    finally:
        app.dependency_overrides.clear()


def test_live_insights_empty_window_returns_200(client, monkeypatch):
    monkeypatch.setattr(live_api, "_active_monitor_ids", lambda: [])
    monkeypatch.setattr(live_api, "_load_insights_window", lambda monitor_id, limit: ([], {}))

    response = client.get("/api/insights/live")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["empty"] is True
    assert payload["generated_at"]


def test_live_insights_non_empty_window_returns_200(client, monkeypatch):
    monkeypatch.setattr(live_api, "_active_monitor_ids", lambda: ["m1"])
    records = [{
        "timestamp": "2026-07-25T12:30:00+08:00",
        "entry_id": "1",
        "monitor_id": "m1",
        "message_action": "消息",
        "message_content": "用户A: 主播真好看",
        "line": "[12:30:00] [消息] 用户A: 主播真好看",
    }]
    monkeypatch.setattr(live_api, "_load_insights_window", lambda monitor_id, limit: (records, {}))

    response = client.get("/api/insights/live?monitor_id=m1")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["empty"] is False
    assert payload["generated_at"]


def test_live_ai_insight_success_path(client, monkeypatch):
    import services.live_insight_config as config_module
    import utils.llm_insights as llm_module

    monkeypatch.setattr(live_api, "_active_monitor_ids", lambda: [])
    monkeypatch.setattr(
        live_api,
        "_load_insights_window",
        lambda monitor_id, limit: ([{"message_action": "消息", "message_content": "用户A: 好看"}], {}),
    )

    class _Config:
        model = "test-model"
        display_name = "测试模型"
        profile_id = "test-profile"

    async def _fake_generate(records, cfg, monitor_id=None):
        return {"sampled_count": 1}

    monkeypatch.setattr(config_module, "get_llm_config", lambda *args, **kwargs: _Config())
    monkeypatch.setattr(llm_module, "generate_ai_insights", _fake_generate)
    live_api._ai_insight_last_call.clear()

    response = client.post(
        "/api/insights/live/ai",
        json={"monitor_id": "m1", "limit": 100, "consent": True},
    )

    assert response.status_code == 200
    assert response.json()["data"]["generated_at"]

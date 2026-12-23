# coding=utf-8
"""T7:/api/live/add 配额与 server 层一致(MAX_ACTIVE_MONITORS),ValueError 返回 422 而非 500。"""
from __future__ import annotations

import pytest
from dy_live import monitor_registry
from fastapi.testclient import TestClient

from api import live as live_api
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


def _running(count: int) -> list[dict]:
    return [
        {"id": f"m{i}", "room_name": f"8800{i}", "room_url": f"https://live.douyin.com/8800{i}", "status": "running"}
        for i in range(count)
    ]


def test_invalid_room_url_returns_422_with_readable_detail(client, monkeypatch):
    import dy_live.server as live_server

    monkeypatch.setattr(live_server, "list_monitors", lambda: [])
    monkeypatch.setattr(live_server, "add_monitor", lambda **_kwargs: pytest.fail("非法链接不应到达 add_monitor"))

    response = client.post("/api/live/add", json={"room_url": "not-a-live-room"})

    assert response.status_code == 422
    assert "无法识别直播间链接或房号" in response.json()["detail"]


def test_route_quota_matches_server_quota(client, monkeypatch, tmp_path):
    import dy_live.server as live_server

    monkeypatch.setattr(monitor_registry, "MAX_ACTIVE_MONITORS", 5)
    monkeypatch.setattr(live_server, "list_monitors", lambda: _running(5))
    monkeypatch.setattr(live_server, "add_monitor", lambda **_kwargs: pytest.fail("超配额不应到达 add_monitor"))
    # 修复前路由会放行到 _resolve_output_dir,打到 tmp_path 避免测试触碰真实 datas/
    monkeypatch.setattr(live_api, "resolve_output_dir", lambda *_args, **_kwargs: str(tmp_path))

    response = client.post("/api/live/add", json={"room_url": "https://live.douyin.com/99999999"})

    assert response.status_code == 429
    detail = response.json()["detail"]
    assert "上限" in detail
    assert "5" in detail


def test_under_quota_is_accepted(client, monkeypatch, tmp_path):
    import dy_live.server as live_server

    monkeypatch.setattr(monitor_registry, "MAX_ACTIVE_MONITORS", 5)
    monkeypatch.setattr(live_server, "list_monitors", lambda: _running(4))
    monkeypatch.setattr(live_server, "add_monitor", lambda **_kwargs: "new-mid")
    monkeypatch.setattr(live_api, "resolve_output_dir", lambda *_args, **_kwargs: str(tmp_path))

    response = client.post("/api/live/add", json={"room_url": "https://live.douyin.com/99999999"})

    assert response.status_code == 200
    assert response.json()["data"]["monitor_id"] == "new-mid"


def test_server_side_value_error_maps_to_422(client, monkeypatch, tmp_path):
    import dy_live.server as live_server

    def _reject(**_kwargs):
        raise ValueError("录制目录不支持 UNC 网络路径，请改用本地路径")

    monkeypatch.setattr(monitor_registry, "MAX_ACTIVE_MONITORS", 5)
    monkeypatch.setattr(live_server, "list_monitors", lambda: [])
    monkeypatch.setattr(live_server, "add_monitor", _reject)
    monkeypatch.setattr(live_api, "resolve_output_dir", lambda *_args, **_kwargs: str(tmp_path))

    response = client.post("/api/live/add", json={"room_url": "https://live.douyin.com/99999999"})

    assert response.status_code == 422
    assert response.json()["detail"] == "录制目录不支持 UNC 网络路径，请改用本地路径"

# coding=utf-8
"""T5:POST /api/live/logs/export 从 JSON body 读取 monitor_id(前端契约),查询串仅兼容。"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from utils.auth import require_auth
from web_server import app

_PROJECT_ROOT = Path(__file__).resolve().parents[1]


async def _allow_auth():
    return True


@pytest.fixture
def client():
    app.dependency_overrides[require_auth] = _allow_auth
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_auth, None)


@pytest.fixture
def export_spy(monkeypatch):
    """记录导出实际使用的 monitor_id:迭代器与文件名两处必须一致。"""
    import dy_live.server as live_server

    seen: dict = {}

    def _fake_iter(monitor_id=None, log_path=None):
        seen["iter_monitor_id"] = monitor_id
        return iter([])

    def _fake_filename(monitor_id=None, export_date=None):
        seen["filename_monitor_id"] = monitor_id
        return "spy.csv"

    monkeypatch.setattr(live_server, "iter_persisted_monitor_logs", _fake_iter)
    monkeypatch.setattr(live_server, "get_log_export_filename", _fake_filename)
    return seen


def test_body_monitor_id_is_used(client, export_spy):
    response = client.post("/api/live/logs/export", json={"monitor_id": "abc"})

    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert export_spy["iter_monitor_id"] == "abc"
    assert export_spy["filename_monitor_id"] == "abc"


def test_missing_body_exports_all_rooms(client, export_spy):
    response = client.post("/api/live/logs/export")

    assert response.status_code == 200
    assert export_spy["iter_monitor_id"] is None
    assert export_spy["filename_monitor_id"] is None


def test_null_body_monitor_id_exports_all_rooms(client, export_spy):
    # 前端未选房间时发送 {"monitor_id": null}
    response = client.post("/api/live/logs/export", json={"monitor_id": None})

    assert response.status_code == 200
    assert export_spy["iter_monitor_id"] is None


def test_query_monitor_id_still_supported(client, export_spy):
    response = client.post("/api/live/logs/export?monitor_id=legacy")

    assert response.status_code == 200
    assert export_spy["iter_monitor_id"] == "legacy"


def test_body_wins_over_query(client, export_spy):
    response = client.post("/api/live/logs/export?monitor_id=fromquery", json={"monitor_id": "frombody"})

    assert response.status_code == 200
    assert export_spy["iter_monitor_id"] == "frombody"


def test_body_monitor_id_too_long_is_rejected(client, export_spy):
    response = client.post("/api/live/logs/export", json={"monitor_id": "x" * 101})

    assert response.status_code == 422


def test_frontend_sends_monitor_id_in_body():
    # 前端已迁移到 React；扫描 frontend/src 下的 TS/TSX 源码，
    # 避免因为页面文件拆分或移动而让契约断言失效。
    sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((_PROJECT_ROOT / "frontend" / "src").rglob("*.ts*"))
    )

    assert "/api/live/logs/export" in sources
    assert "body: JSON.stringify({ monitor_id: monitorId })" in sources

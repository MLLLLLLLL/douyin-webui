# coding: utf-8
"""T6：转写相关路由中的同步阻塞调用（validate_resume / retry_failed / resolve_source→probe_media）
必须在线程池执行，不得占用事件循环线程。"""

from __future__ import annotations

import asyncio
import time
import types

import pytest
from fastapi.testclient import TestClient

import web_server
from utils.auth import require_auth
from web_server import app


def _loop_state() -> str:
    """调用线程上是否有运行中的事件循环：直接在协程里同步调用会得到 'event-loop-thread'。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return "worker-thread"
    return "event-loop-thread"


async def _allow_auth():
    return True


@pytest.fixture(autouse=True)
def _override_auth():
    app.dependency_overrides[require_auth] = _allow_auth
    yield
    app.dependency_overrides.pop(require_auth, None)


class _FakeWorkflowWorker:
    def __init__(self, seen: list[str]):
        self.seen = seen

    def resume(self, workflow_id: str) -> bool:
        self.seen.append(_loop_state())
        time.sleep(0.5)  # 模拟 validate_resume 逐条目同步 ffprobe
        return True

    def retry_failed(self, workflow_id: str) -> bool:
        self.seen.append(_loop_state())
        time.sleep(0.5)  # 模拟逐条目整文件重写清单
        return True


class _FakeWorkflowStore:
    def get_workflow(self, workflow_id: str):
        return types.SimpleNamespace(status="pending")


@pytest.fixture
def workflow_client(monkeypatch):
    from api import transcribe as transcribe_api

    seen: list[str] = []
    monkeypatch.setattr(transcribe_api, "ensure_workflow_worker", lambda: _FakeWorkflowWorker(seen))
    monkeypatch.setattr(transcribe_api, "ensure_workflow_store", lambda: _FakeWorkflowStore())
    # 不用 with：不触发 lifespan（避免启动真实 worker、触碰 datas/）
    return TestClient(app), seen


def test_workflow_resume_validation_runs_off_event_loop(workflow_client):
    client, seen = workflow_client
    resp = client.post("/api/transcribe/workflows/w_1/resume")
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "pending"
    assert seen == ["worker-thread"]


def test_workflow_retry_failed_runs_off_event_loop(workflow_client):
    client, seen = workflow_client
    resp = client.post("/api/transcribe/workflows/w_1/retry-failed")
    assert resp.status_code == 200
    assert seen == ["worker-thread"]


def test_create_task_source_probe_runs_off_event_loop(monkeypatch):
    from services.transcribe.models import SourceNotFoundError

    seen: list[str] = []

    def fake_resolve_source(source: dict) -> dict:
        seen.append(_loop_state())
        time.sleep(0.5)  # 模拟 probe_media 的同步 ffprobe（最长 30 s）
        raise SourceNotFoundError("文件不存在")  # 抛错路径：不触碰 store / worker

    monkeypatch.setattr("services.transcribe.source_resolver.resolve_source", fake_resolve_source)
    client = TestClient(app)
    resp = client.post("/api/transcribe/tasks", json={
        "source": {"type": "path", "path": str(web_server.PROJECT_ROOT / "datas" / "sample.mp4")},
        "extractor": "local",
        "action": "extract_only",  # 跳过引擎预检，直达 resolve_source
        "engine": "auto",
    })
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "source_not_found"
    assert seen == ["worker-thread"]

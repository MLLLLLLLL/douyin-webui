"""Workflow ASR admission failures must not revoke completed media downloads."""
from __future__ import annotations

import io
import os
import time
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.device_downloads import create_download_router
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_models import TranscribeWorkflow, WorkflowManifestItem
from services.transcribe.workflow_runner import WorkflowRunner
from services.transcribe.workflow_store import WorkflowStore
from utils.media_catalog import completed_media_records, register_media_file


VIDEO = b"complete-video"


@pytest.fixture
def downloads(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    for name in ("DOUYIN_GET_ACCESS_KEY", "DOUYIN_GET_FORCE_AUTH",
                 "DOUYIN_GET_PUBLIC_ORIGIN", "TRANSCRIBE_ALLOWED_ROOTS"):
        monkeypatch.delenv(name, raising=False)
    workflows = WorkflowStore(tmp_path / "datas" / "workflows")
    tasks = TranscribeTaskStore(tmp_path / "datas" / "transcribe")
    app = FastAPI()
    # Reopen the real stores so download eligibility depends on durable state.
    app.include_router(create_download_router(
        lambda: WorkflowStore(workflows.root),
        lambda: TranscribeTaskStore(tasks.root),
    ), prefix="/api")
    with TestClient(app) as client:
        yield client, tmp_path, workflows, tasks


def _media(root: Path) -> Path:
    path = root / "datas" / "media_datas" / "video.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(VIDEO)
    _quiet(path)
    return path


def _quiet(path: Path) -> None:
    old = time.time() - 120
    os.utime(path, (old, old))


def _manifest(workflows, path, *, wid="w_rejected", status="downloaded",
              error_code="", size_bytes=None, duration_sec=60, **workflow_options):
    workflow = TranscribeWorkflow(
        workflow_id=wid, source_type="single_work",
        source_url="https://example.invalid/video/1", download_dir=str(path.parent),
        **workflow_options,
    )
    workflows.create_workflow(workflow)
    workflows.upsert_manifest_item(wid, WorkflowManifestItem(
        item_id="video", title="完整视频", relative_path=path.name,
        status=status, error_code=error_code, size_bytes=size_bytes,
        duration_sec=duration_sec,
    ))
    return workflow


def _reject_cloud_child(downloads, reason, *, ledger):
    _, root, workflows, tasks = downloads
    path = _media(root)
    if ledger:
        assert register_media_file(path)
        assert len(completed_media_records(root)) == 1
    options = {"requested_engine": "mimo_asr"}
    if reason == "batch":
        options["max_cloud_files"] = 1
    elif reason == "budget":
        options.update(max_estimated_cost=0.5,
                       model_snapshot={"estimated_cost_per_minute": 1.0})
    workflow = _manifest(workflows, path, size_bytes=len(VIDEO),
                         duration_sec=7201 if reason == "duration" else 60,
                         **options)
    if reason == "batch":
        workflows.upsert_manifest_item(workflow.workflow_id, WorkflowManifestItem(
            item_id="reserved", child_task_id="t_reserved", child_status="done",
        ))
    # Each real admission check rejects before reaching a worker/cloud call.
    runner = WorkflowRunner(workflows, tasks, task_worker=None, adapter=None)
    assert runner.create_child_task(workflow.workflow_id, "video") is None
    persisted = WorkflowStore(workflows.root).get_manifest_item(workflow.workflow_id, "video")
    assert persisted.status == "failed"
    assert persisted.error_code == {
        "duration": "cloud_input_too_large", "batch": "cloud_batch_limit_reached",
        "budget": "cloud_budget_exceeded",
    }[reason]
    assert persisted.size_bytes == len(VIDEO)
    assert not persisted.child_task_id
    assert tasks.list_tasks()["total"] == 0
    assert path.read_bytes() == VIDEO
    return path


def _items(client):
    response = client.get("/api/downloads/files")
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def _assert_downloadable(client):
    items = _items(client)
    assert len(items) == 1, "ASR admission failure hid an already completed video"
    item = items[0]
    single = client.get(item["download_url"])
    assert single.status_code == 200, single.text
    assert single.content == VIDEO
    packaged = client.post("/api/downloads/archives", json={"ids": [item["id"]]})
    assert packaged.status_code == 200, packaged.text
    archive = client.get(packaged.json()["data"]["download_url"])
    assert archive.status_code == 200, archive.text
    with zipfile.ZipFile(io.BytesIO(archive.content)) as pack:
        assert pack.namelist() == [item["name"]]
        assert pack.read(item["name"]) == VIDEO


@pytest.mark.parametrize("reason", ["duration", "batch", "budget"])
@pytest.mark.parametrize("ledger", [True, False], ids=["producer-ledger", "legacy-manifest-size"])
def test_cloud_rejection_preserves_completed_media_downloads(downloads, reason, ledger):
    _reject_cloud_child(downloads, reason, ledger=ledger)
    _assert_downloadable(downloads[0])


@pytest.mark.parametrize("status,error_code,known_size", [
    ("failed", "download_failed", False),
    ("failed", "download_failed", True),
    ("failed", "cloud_input_too_large", False),
    ("downloading", "", False),
])
def test_unfinished_manifest_without_completion_evidence_stays_hidden(
    downloads, status, error_code, known_size,
):
    client, root, workflows, _ = downloads
    path = _media(root)
    _manifest(workflows, path, status=status, error_code=error_code,
              size_bytes=len(VIDEO) if known_size else None)
    assert _items(client) == []


@pytest.mark.parametrize("blocked_status", ["failed", "downloading"])
def test_independent_completed_workflow_authorizes_shared_path(downloads, blocked_status):
    client, root, workflows, _ = downloads
    path = _media(root)
    _manifest(workflows, path, wid="w_complete", size_bytes=len(VIDEO))
    _manifest(workflows, path, wid="w_incomplete", status=blocked_status)
    _assert_downloadable(client)


@pytest.mark.parametrize("ledger", [True, False], ids=["producer-ledger", "legacy-manifest-size"])
def test_changed_source_cannot_reuse_completion_before_cloud_rejection(downloads, ledger):
    client, *_ = downloads
    path = _reject_cloud_child(downloads, "duration", ledger=ledger)
    path.write_bytes(b"replaced and incomplete media")
    _quiet(path)
    assert _items(client) == [], "stale completion must not fall back to a quiet collection scan"

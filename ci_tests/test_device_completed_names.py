"""A completed producer record outranks guesses based on user media names."""
import io
import os
import time
import zipfile
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.device_downloads import create_download_router
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_models import TranscribeWorkflow, WorkflowManifestItem
from services.transcribe.workflow_store import WorkflowStore
from utils.media_catalog import register_media_file


@pytest.fixture
def completed_media(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    for key in ("DOUYIN_GET_ACCESS_KEY", "DOUYIN_GET_FORCE_AUTH", "DOUYIN_GET_PUBLIC_ORIGIN"):
        monkeypatch.delenv(key, raising=False)
    tasks = TranscribeTaskStore(tmp_path / "datas" / "transcribe")
    workflows = WorkflowStore(tmp_path / "datas" / "transcribe" / "workflows")
    app = FastAPI()
    app.include_router(create_download_router(lambda: workflows, lambda: tasks), prefix="/api")
    with TestClient(app) as client:
        yield tmp_path, workflows, client


@pytest.mark.parametrize("prefix, filename", [
    ("temp_holiday", "temp_holiday_123.mp4"),
    ("chunk_story", "chunk_story_123.mp4"),
    (".hidden_title", "hidden_title_123.mp4"),
])
@pytest.mark.parametrize("proof", ["producer", "workflow"])
def test_completed_work_with_temporary_looking_title_downloads(completed_media, prefix, filename, proof):
    root, workflows, client = completed_media
    base = root / "datas" / "Downloads" / "single" / "media_datas"
    path = base / "author_456" / f"{prefix}_123" / "video.mp4"
    path.parent.mkdir(parents=True)
    content = b"complete video belonging to a real work"
    path.write_bytes(content)
    if proof == "producer":
        assert register_media_file(path)
    else:
        workflows.create_workflow(TranscribeWorkflow(
            workflow_id="complete", source_type="single_work", source_url="https://example.invalid/123",
            download_dir=str(base),
        ))
        workflows.upsert_manifest_item("complete", WorkflowManifestItem(
            item_id="work", status="downloaded", relative_path=str(path.relative_to(base)), size_bytes=len(content),
        ))
    response = client.get("/api/downloads/files")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 1
    item = data["items"][0]
    assert item["name"] == filename
    assert client.get(item["download_url"]).content == content
    archive = client.post("/api/downloads/archives", json={"ids": [item["id"]]})
    assert archive.status_code == 200
    payload = client.get(archive.json()["data"]["download_url"])
    with zipfile.ZipFile(io.BytesIO(payload.content)) as pack:
        assert pack.read(item["name"]) == content


def test_changed_producer_fingerprint_cannot_fall_back_to_quiet_scan(completed_media):
    root, _, client = completed_media
    path = root / "datas" / "media_datas" / "clip.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"complete original")
    assert register_media_file(path)
    path.write_bytes(b"unfinished replacement")
    stale = time.time() - 60
    os.utime(path, (stale, stale))
    assert client.get("/api/downloads/files").json()["data"]["items"] == []


@pytest.mark.parametrize("title, expected", [
    ("NUL", "_NUL.mp4"),
    ("con", "_con.mp4"),
    ("AUX", "_AUX.mp4"),
    ("PRN", "_PRN.mp4"),
    ("COM1", "_COM1.mp4"),
    ("LPT9", "_LPT9.mp4"),
    ("COM¹", "_COM¹.mp4"),
    ("NUL.report", "_NUL.report.mp4"),
    ("NUL ", "_NUL.mp4"),
    ("CONIN$", "_CONIN$.mp4"),
    ("COM10", "COM10.mp4"),
    ("普通作品", "普通作品.mp4"),
])
def test_workflow_titles_are_portable_download_and_archive_names(completed_media, title, expected):
    root, workflows, client = completed_media
    base = root / "source"
    base.mkdir()
    content = b"complete video with a user supplied title"
    (base / "clip.mp4").write_bytes(content)
    workflows.create_workflow(TranscribeWorkflow(
        workflow_id="titled", source_type="single_work", source_url="https://example.invalid/123",
        download_dir=str(base),
    ))
    workflows.upsert_manifest_item("titled", WorkflowManifestItem(
        item_id="work", status="downloaded", relative_path="clip.mp4", title=title, size_bytes=len(content),
    ))
    item = client.get("/api/downloads/files").json()["data"]["items"][0]
    assert item["name"] == expected
    download = client.get(item["download_url"])
    assert download.content == content
    assert expected in unquote(download.headers["content-disposition"])
    archive = client.post("/api/downloads/archives", json={"ids": [item["id"]]})
    assert archive.status_code == 200
    payload = client.get(archive.json()["data"]["download_url"])
    with zipfile.ZipFile(io.BytesIO(payload.content)) as pack:
        assert pack.namelist() == [expected]
        extracted = root / "extracted"
        pack.extractall(extracted)
    assert (extracted / expected).read_bytes() == content

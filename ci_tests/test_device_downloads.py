"""Device downloads exercise only isolated media and real authenticated routes."""
from __future__ import annotations

import importlib
import asyncio
import io
import json
import os
import subprocess
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event

import pytest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.transcribe.models import TranscribeTask
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_models import TranscribeWorkflow, WorkflowManifestItem
from services.transcribe.workflow_store import WorkflowStore
from utils.auth import auth_router


@pytest.fixture
def fake_media_urls(monkeypatch):
    """假 transport 用例专用：放行 URL 校验，安全用例仍走真实校验。"""
    from utils import data_util

    monkeypatch.setattr(data_util, "validate_download_url", lambda url: url)


def test_download_module_provides_router_factory():
    assert importlib.util.find_spec("services.device_downloads"), "设备下载路由尚未实现"
    assert callable(importlib.import_module("services.device_downloads").create_download_router)


@pytest.fixture
def downloads(tmp_path, monkeypatch):
    module = importlib.import_module("services.device_downloads")
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    monkeypatch.delenv("DOUYIN_GET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("DOUYIN_GET_FORCE_AUTH", raising=False)
    monkeypatch.delenv("DOUYIN_GET_PUBLIC_ORIGIN", raising=False)
    monkeypatch.delenv("TRANSCRIBE_ALLOWED_ROOTS", raising=False)
    workflows = WorkflowStore(tmp_path / "datas" / "workflows")
    tasks = TranscribeTaskStore(tmp_path / "datas" / "transcribe")
    app = FastAPI()
    app.include_router(auth_router, prefix="/api")
    app.include_router(module.create_download_router(lambda: workflows, lambda: tasks), prefix="/api")
    with TestClient(app) as client:
        yield client, tmp_path, workflows, tasks, module


def media(root, name, content=b"0123456789"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    old = time.time() - 120
    os.utime(path, (old, old))
    return path


def listing(client, **params):
    response = client.get("/api/downloads/files", params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def workflow(store, root, relative_path, *, status="downloaded", wid="work1"):
    store.create_workflow(TranscribeWorkflow(workflow_id=wid, source_type="single_work",
                                           source_url="https://example.invalid/video/1", download_dir=str(root)))
    store.upsert_manifest_item(wid, WorkflowManifestItem(item_id="item1", status=status,
                                                       relative_path=relative_path))


def test_catalog_pagination_filter_and_opaque_stable_ids(downloads):
    client, root, _, _, _ = downloads
    base = root / "datas" / "media_datas"
    media(base, "作者/海边视频.mp4")
    media(base, "作者/中文音频.m4a")
    media(root / "datas" / "secrets", "secret.mp4")
    media(base, "empty.wav", b"")
    media(base, "download.mp4.part")
    media(base, "temp_pending.mp4")
    media(base, "not_media.json")
    data = listing(client)
    assert data["total"] == 2
    assert data["limit"] == 50 and data["offset"] == 0
    assert data["limits"] == {"max_files": 100, "max_bytes": 2 * 1024 ** 3}
    assert len(listing(client, limit=1, offset=1)["items"]) == 1
    assert listing(client, kind="audio")["items"][0]["name"] == "中文音频.m4a"
    assert listing(client, q="海边")["total"] == 1
    for item in data["items"]:
        assert set(item) == {"id", "name", "kind", "size_bytes", "modified_at", "source", "download_url"}
        assert len(item["id"]) == 64
        assert item["size_bytes"] == 10
        assert str(root) not in json.dumps(item, ensure_ascii=False)
    assert {i["id"] for i in listing(client)["items"]} == {i["id"] for i in data["items"]}
    for params in ({"kind": "secret"}, {"limit": 0}, {"limit": 201}, {"offset": -1}):
        assert client.get("/api/downloads/files", params=params).status_code == 422


def test_download_attachment_range_deleted_and_bad_ids(downloads):
    client, root, *_ = downloads
    path = media(root / "datas" / "media_datas", "中文视频.mp4")
    item = listing(client)["items"][0]
    response = client.get(item["download_url"])
    assert response.content == b"0123456789"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "filename*=utf-8''" in response.headers["content-disposition"].lower()
    assert response.headers["cache-control"] == "private, no-store"
    partial = client.get(item["download_url"], headers={"Range": "bytes=2-4"})
    assert partial.status_code == 206 and partial.content == b"234"
    assert partial.headers["content-range"] == "bytes 2-4/10"
    assert client.get(item["download_url"], headers={"Range": "bytes=100-200"}).status_code == 416
    path.unlink()
    assert client.get(item["download_url"]).status_code == 404
    assert client.get("/api/downloads/files/" + "f" * 64 + "/download").status_code == 404
    assert client.get("/api/downloads/files/C%3Asecret/download").status_code == 404


def test_catalog_hides_recent_and_active_workflow_downloads(downloads):
    client, root, workflows, _, _ = downloads
    base = root / "datas" / "media_datas"
    recent = media(base, "recent.mp4")
    os.utime(recent, None)
    media(base, "in_progress.mp4")
    workflow(workflows, base, "in_progress.mp4", status="downloading")
    assert listing(client)["items"] == []


def test_custom_collection_media_root_without_private_folder_scan(downloads):
    client, root, *_ = downloads
    media(root / "datas" / "自定义采集" / "media_datas", "小视频.mp4")
    media(root / "datas" / "config" / "media_datas", "secret.mp4")
    media(root / "datas" / "unrelated", "not_collected.mp4")
    assert [item["name"] for item in listing(client)["items"]] == ["小视频.mp4"]


@pytest.mark.parametrize("kind", ["single", "user", "search", "deep"])
def test_default_web_collection_directories_are_catalogued(downloads, kind):
    client, root, *_ = downloads
    media(root / "datas" / "Downloads" / kind / "media_datas", "已下载.mp4")
    assert listing(client)["total"] == 1


def test_completed_download_index_covers_arbitrary_custom_directory(downloads):
    client, root, *_ = downloads
    assert importlib.util.find_spec("utils.media_catalog"), "缺少持久化完成文件索引"
    registry = importlib.import_module("utils.media_catalog")
    path = media(root / "outside_runtime_style" / "a" / "b", "自定义.mp4")
    assert listing(client)["total"] == 0
    assert registry.register_media_file(path)
    assert [item["name"] for item in listing(client)["items"]] == ["自定义.mp4"]
    path.write_bytes(b"replaced incomplete content")
    assert listing(client)["total"] == 0


def test_export_writable_legacy_index_cannot_authorize_private_media(downloads):
    client, root, *_ = downloads
    private = media(root / "private", "secret.mp4")
    forged = {"path": str(private), "source": "collection"}
    (root / "datas" / "device_media_index.jsonl").write_text("\n" + json.dumps(forged) + "\n", encoding="utf-8-sig")
    assert listing(client)["items"] == []


@pytest.mark.parametrize("extra", [{}, {"size": 10}, {"size": True, "mtime_ns": 1}, {"size": 10, "mtime_ns": 1}])
def test_private_index_requires_complete_matching_metadata(downloads, extra):
    client, root, *_ = downloads
    private = media(root / "private", "secret.mp4")
    index = root / ".device-downloads" / "media-index.jsonl"
    index.parent.mkdir()
    index.write_text(json.dumps({"version": 1, "path": str(private), "source": "collection", **extra}) + "\n", encoding="utf-8")
    assert listing(client)["items"] == []


@pytest.mark.parametrize("fail", [False, True])
def test_legacy_download_only_publishes_complete_video(downloads, monkeypatch, fail, fake_media_urls):
    client, root, *_ = downloads
    from utils import data_util
    target = root / "custom_legacy"
    target.mkdir()
    class Response:
        status_code = 200
        headers = {"content-length": "10", "content-type": "video/mp4"}
        def raise_for_status(self):
            pass
        def close(self):
            pass
        def iter_content(self, chunk_size):
            yield b"01234"
            assert not (target / "片段.mp4").exists()
            assert listing(client)["total"] == 0
            if fail:
                raise data_util.requests.ConnectionError("simulated disconnect")
            yield b"56789"
    monkeypatch.setattr(data_util.requests, "get", lambda *a, **kw: Response())
    if fail:
        with pytest.raises(data_util.requests.ConnectionError):
            data_util.download_media(str(target), "片段", "https://example.invalid/video.mp4", "video")
        assert listing(client)["total"] == 0
        assert not (target / "片段.mp4").exists()
    else:
        data_util.download_media(str(target), "片段", "https://example.invalid/video.mp4", "video")
        assert (target / "片段.mp4").read_bytes() == b"0123456789"
        assert listing(client)["items"][0]["name"] == "片段.mp4"


def test_legacy_partial_resume_accepts_chunked_response_without_length(downloads, monkeypatch, fake_media_urls):
    _, root, *_ = downloads
    from utils import data_util
    target = root / "resumed"
    target.mkdir()
    (target / "clip.mp4.part").write_bytes(b"01")
    class Response:
        status_code = 206
        headers = {"content-type": "video/mp4", "content-range": "bytes 2-3/4"}
        def raise_for_status(self):
            pass
        def close(self):
            pass
        def iter_content(self, chunk_size):
            yield b"23"
    monkeypatch.setattr(data_util.requests, "get", lambda *a, **kw: Response())
    data_util.download_media(str(target), "clip", "https://example.invalid/video.mp4", "video")
    assert (target / "clip.mp4").read_bytes() == b"0123"


def test_custom_live_completed_state_is_catalogued(downloads):
    client, root, *_ = downloads
    base = root / "custom_live"
    completed = media(base, "room_done.flv")
    from utils.media_catalog import register_media_file
    assert register_media_file(completed, source="live")
    states = [{"id": "done", "live_id": "room", "status": "stopped", "stopped_at": time.time() - 90,
               "output_dir": str(base)}]
    (root / "datas" / "monitor_states.json").write_text(json.dumps(states), encoding="utf-8")
    assert [item["name"] for item in listing(client)["items"]] == ["room_done.flv"]


def test_generic_video_names_remain_searchable_by_work_title(downloads):
    client, root, *_ = downloads
    base = root / "datas" / "media_datas"
    media(base, "海边散步_123/video.mp4")
    media(base, "山上日出_456/video.mp4")
    assert [item["name"] for item in listing(client, q="海边")["items"]] == ["海边散步_123.mp4"]
    assert listing(client, q="山上")["total"] == 1


@pytest.mark.parametrize("fail", [False, True])
def test_collect_downloader_registers_only_complete_output(downloads, monkeypatch, fail):
    client, root, *_ = downloads
    from services.collect.downloader import MediaDownloader
    downloader = MediaDownloader(upload_dir=str(root / "fully_custom"))
    async def get_client():
        return None
    @asynccontextmanager
    async def stream(*args):
        yield httpx.Response(200, content=b"video", headers={"content-length": "20" if fail else "5"})
    monkeypatch.setattr(downloader, "_get_client", get_client)
    monkeypatch.setattr(downloader, "_stream_safe", stream)
    result = asyncio.run(downloader.download("https://example.invalid/video.mp4", "videos", max_retries=0))
    assert bool(result) is (not fail)
    assert listing(client)["total"] == (0 if fail else 1)


def test_recorder_indexes_closed_recording_without_monitor_history(downloads, monkeypatch):
    client, root, *_ = downloads
    from dy_live.server import DouyinLive
    base = root / "datas" / "custom_recording"
    live = DouyinLive.__new__(DouyinLive)
    live.record_dir = str(base)
    live.live_id = "room"
    live._session_key = "room_saved"
    live._stop_requested = False
    live._fetch_stream_url = lambda: "https://example.invalid/live"
    live._log = lambda *a: None
    class Process:
        def __init__(self, *args, stdout, **kwargs):
            stdout.write(b"recorded stream")
            stdout.flush()
            assert listing(client)["total"] == 0
        def poll(self):
            return 0
        def wait(self, *args, **kwargs):
            return 0
    monkeypatch.setattr(subprocess, "Popen", Process)
    live._recorder("saved")
    assert [item["name"] for item in listing(client)["items"]] == ["room_saved.flv"]


def test_startup_preserves_completed_recordings_before_state_pruning(downloads, monkeypatch):
    client, root, *_ = downloads
    from dy_live import server
    from dy_live import monitor_registry
    base = root / "datas" / "old_recording"
    media(base, "room_old.flv")
    state_path = root / "datas" / "monitor_states.json"
    state_path.write_text(json.dumps([{"id": "old", "live_id": "room", "status": "stopped",
                                      "stopped_at": time.time() - 90, "output_dir": str(base)}]), encoding="utf-8")
    monkeypatch.setattr(monitor_registry, "state_path", state_path)
    monkeypatch.setattr(server, "_cleanup_orphan_csv_exports", lambda: None)
    monkeypatch.setattr(server, "cleanup_orphan_cloud_audio", lambda _: None)
    monkeypatch.setattr(server, "_save_monitors", lambda: state_path.write_text("[]", encoding="utf-8"))
    assert server.cleanup_monitors_on_startup() == 1
    assert [item["name"] for item in listing(client)["items"]] == ["room_old.flv"]


def test_workflow_manifest_allows_completed_media_and_rejects_escape(downloads):
    client, root, workflows, _, _ = downloads
    base = root / "chosen_downloads"
    media(base, "media_datas/工作流.mp4")
    media(root, "outside.wav")
    workflow(workflows, base, "media_datas/工作流.mp4")
    workflow(workflows, base, "../outside.wav", wid="escape")
    workflow(workflows, base, str(root / "outside.wav"), wid="absolute")
    workflow(workflows, base, "\\\\host\\share\\secret.wav", wid="network")
    items = listing(client)["items"]
    assert [item["name"] for item in items] == ["工作流.mp4"]
    assert items[0]["source"] == "workflow"


def test_terminal_task_audio_and_verified_upload_source_only(downloads):
    client, root, _, tasks, _ = downloads
    draft = media(tasks.root / "drafts", "draft_example.mp4")
    secret = media(root / "datas" / "secrets", "private.mp4")
    media(tasks.root / "done_task", "audio.wav")
    media(tasks.root / "active_task", "audio.wav")
    tasks.create_task(TranscribeTask(task_id="done_task", status="done", resolved_path=str(draft),
                                    source={"display_name": "原始视频"}, media_size_bytes=10))
    tasks.create_task(TranscribeTask(task_id="active_task", status="extracting"))
    tasks.create_task(TranscribeTask(task_id="bad_source", status="done", resolved_path=str(secret),
                                    media_size_bytes=10))
    items = listing(client)["items"]
    assert len(items) == 2
    assert {item["kind"] for item in items} == {"audio", "video"}
    assert all(item["source"] == "transcribe" for item in items)
    assert all("private" not in item["name"] for item in items)


def test_interrupted_extraction_does_not_publish_partial_audio(downloads):
    client, _, _, tasks, _ = downloads
    media(tasks.root / "partial", "audio.wav")
    media(tasks.root / "extracted", "audio.wav")
    media(tasks.root / "changed", "audio.wav")
    tasks.create_task(TranscribeTask(task_id="partial", status="interrupted", retain_audio=True))
    tasks.create_task(TranscribeTask(task_id="extracted", status="failed", retain_audio=True, audio_size_bytes=10))
    tasks.create_task(TranscribeTask(task_id="changed", status="failed", retain_audio=True, audio_size_bytes=20))
    assert [item["name"] for item in listing(client)["items"]] == ["extracted_音频.wav"]


def test_live_only_completed_default_recordings_no_audio_chunks(downloads):
    client, root, *_ = downloads
    base = root / "datas" / "Downloads" / "live"
    completed = media(base, "room_done.flv")
    from utils.media_catalog import register_media_file
    assert register_media_file(completed, source="live")
    media(base, "room_active.flv")
    media(base, "room_orphan.flv")
    media(base, "room_done/audio/chunk_0000.wav")
    states = [{"id": "done", "live_id": "room", "status": "stopped", "stopped_at": time.time() - 90},
              {"id": "active", "live_id": "room", "status": "running"}]
    (root / "datas" / "monitor_states.json").write_text(json.dumps(states), encoding="utf-8")
    assert [item["name"] for item in listing(client)["items"]] == ["room_done.flv"]


@pytest.mark.parametrize("unsafe", ["\\\\server\\share", "//server/share", "\\/server/share", "https://server/media"])
def test_network_roots_rejected_before_filesystem_access(downloads, monkeypatch, unsafe):
    client, root, workflows, _, _ = downloads
    workflow(workflows, unsafe, "secret.mp4")
    real_lstat = Path.lstat
    def guarded(path, *args, **kwargs):
        assert not str(path).replace("\\", "/").startswith("//")
        return real_lstat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", guarded)
    assert listing(client)["items"] == []


def test_symlinks_and_directory_media_are_excluded(downloads):
    client, root, workflows, _, _ = downloads
    base = root / "datas" / "media_datas"
    base.mkdir(parents=True)
    outside = media(root / "private", "secret.mp4")
    (base / "directory.mp4").mkdir()
    try:
        (base / "link.mp4").symlink_to(outside)
        (base / "escape").symlink_to(outside.parent, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            pytest.skip(f"当前系统不允许创建符号链接: {exc}")
        # Windows directory junctions need no symbolic-link privilege and must
        # receive exactly the same pre-traversal rejection.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(base / "escape"), str(outside.parent)],
                       check=True, capture_output=True)
    workflow(workflows, base / "escape", "secret.mp4")
    assert listing(client)["items"] == []


def test_archive_unicode_duplicate_names_range_and_cleanup(downloads, monkeypatch):
    client, root, _, _, module = downloads
    media(root / "datas" / "media_datas", "甲/同名.mp4", b"first")
    media(root / "datas" / "media_datas", "乙/同名.mp4", b"second")
    ids = [item["id"] for item in listing(client)["items"]]
    response = client.post("/api/downloads/archives", json={"ids": ids})
    assert response.status_code == 200, response.text
    archive = response.json()["data"]
    assert archive["expires_in"] > 0 and archive["filename"].endswith(".zip")
    body = client.get(archive["download_url"])
    assert body.status_code == 200 and body.headers["cache-control"] == "private, no-store"
    with zipfile.ZipFile(io.BytesIO(body.content)) as zipped:
        assert len(set(zipped.namelist())) == 2
        assert set(zipped.read(name) for name in zipped.namelist()) == {b"first", b"second"}
        assert all("/" not in name and "\\" not in name and "同名" in name for name in zipped.namelist())
        assert all(info.compress_type == zipfile.ZIP_STORED for info in zipped.infolist())
    retry = client.get(archive["download_url"], headers={"Range": "bytes=0-9"})
    assert retry.status_code == 206 and retry.content == body.content[:10]
    # Expiration is checked at access as well as during opportunistic cleanup.
    clock = module.time.time
    monkeypatch.setattr(module.time, "time", lambda: clock() + archive["expires_in"] + 1)
    assert client.get(archive["download_url"]).status_code == 404
    assert not list((root / "datas" / "device_downloads").glob("*.zip"))


def test_archive_rejects_bad_ids_limits_and_missing_media(downloads, monkeypatch):
    client, root, _, _, module = downloads
    path = media(root / "datas" / "media_datas", "one.mp4")
    item_id = listing(client)["items"][0]["id"]
    for body in ({"ids": []}, {"ids": ["../secret"]}, {"ids": [item_id] * 101}):
        assert client.post("/api/downloads/archives", json=body).status_code == 422
    assert client.post("/api/downloads/archives", json={"ids": ["f" * 64]}).status_code == 404
    monkeypatch.setattr(module, "MAX_ARCHIVE_BYTES", 9)
    assert client.post("/api/downloads/archives", json={"ids": [item_id]}).status_code == 413
    path.unlink()
    assert client.post("/api/downloads/archives", json={"ids": [item_id]}).status_code == 404


def test_archive_disk_failure_removes_partial_files(downloads, monkeypatch):
    client, root, _, _, module = downloads
    media(root / "datas" / "media_datas", "one.mp4")
    item_id = listing(client)["items"][0]["id"]
    def fail_write(*args, **kwargs):
        raise OSError(28, "No space left on device", "PRIVATE_SECRET_PATH")
    monkeypatch.setattr(module.zipfile.ZipFile, "write", fail_write)
    response = client.post("/api/downloads/archives", json={"ids": [item_id]})
    assert response.status_code == 507 and "PRIVATE_SECRET_PATH" not in response.text
    assert not list((root / "datas" / "device_downloads").glob("*"))


def test_archive_refuses_file_changed_during_copy(downloads, monkeypatch):
    client, root, _, _, module = downloads
    path = media(root / "datas" / "media_datas", "one.mp4")
    item_id = listing(client)["items"][0]["id"]
    real_write = module.zipfile.ZipFile.write
    def mutate_after_copy(*args, **kwargs):
        result = real_write(*args, **kwargs)
        path.write_bytes(b"changed while packing")
        return result
    monkeypatch.setattr(module.zipfile.ZipFile, "write", mutate_after_copy)
    response = client.post("/api/downloads/archives", json={"ids": [item_id]})
    assert response.status_code == 409
    assert not list((root / "datas" / "device_downloads").glob("*"))


def test_archive_storage_budget_rejects_low_disk_space(downloads, monkeypatch):
    client, root, _, _, module = downloads
    media(root / "datas" / "media_datas", "one.mp4")
    item_id = listing(client)["items"][0]["id"]
    usage = module.shutil.disk_usage(root)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _: type(usage)(usage.total, usage.total, 0))
    response = client.post("/api/downloads/archives", json={"ids": [item_id]})
    assert response.status_code == 507
    assert not list((root / "datas" / "device_downloads").glob("*"))


def test_archive_jobs_are_bounded_and_do_not_block_catalog(downloads, monkeypatch):
    client, root, _, _, module = downloads
    media(root / "datas" / "media_datas", "one.mp4")
    item_id = listing(client)["items"][0]["id"]
    entered, release = Event(), Event()
    real_write = module.zipfile.ZipFile.write
    count = []
    def slow_write(*args, **kwargs):
        count.append(1)
        if len(count) == 2:
            entered.set()
        assert release.wait(10)
        return real_write(*args, **kwargs)
    monkeypatch.setattr(module.zipfile.ZipFile, "write", slow_write)
    with ThreadPoolExecutor(2) as executor:
        jobs = [executor.submit(client.post, "/api/downloads/archives", json={"ids": [item_id]}) for _ in range(2)]
        try:
            assert entered.wait(10)
            assert listing(client)["total"] == 1
            assert client.post("/api/downloads/archives", json={"ids": [item_id]}).status_code == 429
        finally:
            release.set()
        assert all(job.result().status_code == 200 for job in jobs)


def test_all_download_routes_require_auth_and_cookie_posts_same_origin(downloads, monkeypatch):
    client, root, *_ = downloads
    media(root / "datas" / "media_datas", "one.mp4")
    item = listing(client)["items"][0]
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "test-only-device-download-password")
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    for method, url, kwargs in [("get", "/api/downloads/files", {}), ("get", item["download_url"], {}),
                                ("post", "/api/downloads/archives", {"json": {"ids": [item["id"]]}}),
                                ("get", "/api/downloads/archives/" + "a" * 32, {})]:
        assert getattr(client, method)(url, **kwargs).status_code == 401
    assert client.post("/api/auth/login", json={"password": "test-only-device-download-password"}).status_code == 200
    assert client.get(item["download_url"]).status_code == 200
    assert client.post("/api/downloads/archives", json={"ids": [item["id"]]},
                       headers={"Origin": "https://evil.invalid"}).status_code == 403
    assert client.post("/api/downloads/archives", json={"ids": [item["id"]]},
                       headers={"Origin": "http://testserver"}).status_code == 200


def test_local_no_auth_also_blocks_cross_site_archives(downloads):
    client, *_ = downloads
    response = client.post("/api/downloads/archives", json={"ids": ["a" * 64]},
                           headers={"Origin": "https://evil.invalid"})
    assert response.status_code == 403

"""Device downloads wait for the real recorder to close its final output."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dy_live import monitor_lifecycle, monitor_registry, server
from services.device_downloads import create_download_router
from services.transcribe import source_resolver
from services.transcribe.models import InvalidMediaError, SourceNotFoundError, TranscribeTask
from services.transcribe.queue_worker import TranscribeQueueWorker
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_store import WorkflowStore
from utils.auth import auth_router
from utils.media_catalog import completed_media_records


@pytest.fixture
def live_downloads(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "1")
    for name in ("DOUYIN_GET_ACCESS_KEY", "DOUYIN_GET_FORCE_AUTH",
                 "DOUYIN_GET_PUBLIC_ORIGIN", "TRANSCRIBE_ALLOWED_ROOTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(monitor_lifecycle, "_get_runtime_root", lambda: tmp_path)
    monkeypatch.setattr(monitor_registry, "state_path", tmp_path / "datas" / "monitor_states.json")
    monkeypatch.setattr(monitor_registry, "logs_dir", tmp_path / "datas" / "live_logs")
    for name in ("monitors", "finalized_states", "finalizing_jobs", "draining",
                 "completed_transcript_files", "pending_audio_cleanup"):
        monkeypatch.setattr(monitor_registry, name, {})
    workflows = WorkflowStore(tmp_path / "datas" / "workflows")
    tasks = TranscribeTaskStore(tmp_path / "datas" / "transcribe")
    app = FastAPI()
    app.include_router(auth_router, prefix="/api")
    app.include_router(create_download_router(lambda: workflows, lambda: tasks), prefix="/api")
    with TestClient(app) as client:
        yield client, tmp_path, tasks


def _listing(client):
    response = client.get("/api/downloads/files")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _file_id(path):
    # The real ID is stable even if a client retained it from an earlier visit.
    return hashlib.sha256(os.path.normcase(str(path)).encode("utf-8")).hexdigest()


def _assert_hidden(client, path, surface):
    if surface == "list":
        assert _listing(client)["items"] == [], "an open recorder was published in the device list"
    elif surface == "single":
        response = client.get(f"/api/downloads/files/{_file_id(path)}/download")
        assert response.status_code == 404, "an open recorder could be downloaded"
        assert response.json()["detail"]["code"] == "media_not_found"
    else:
        response = client.post("/api/downloads/archives", json={"ids": [_file_id(path)]})
        assert response.status_code == 404, "an open recorder could be copied into a ZIP"
        assert response.json()["detail"]["code"] == "media_not_found"


def _assert_complete(client, path):
    items = _listing(client)["items"]
    assert len(items) == 1
    item = items[0]
    expected_name = f"{path.parent.name}.flv" if path.name == "recording.flv" else path.name
    assert (item["id"], item["name"], item["source"], item["size_bytes"]) == (
        _file_id(path), expected_name, "live", 20)
    response = client.get(item["download_url"])
    assert response.status_code == 200
    assert response.content == b"0123456789abcdefghij"
    response = client.post("/api/downloads/archives", json={"ids": [item["id"]]})
    assert response.status_code == 200, response.text
    response = client.get(response.json()["data"]["download_url"])
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == [expected_name]
        assert archive.read(expected_name) == b"0123456789abcdefghij"


@contextmanager
def _open_recorder(root, monkeypatch, *, overlap=False, old_mtime=True):
    """Pause only the external streamlink boundary; recorder lifecycle stays real."""
    record_dir = root / "datas" / "media_datas" if overlap else root / "datas" / "Downloads" / "live"
    item = server.DouyinLive("123", None, enable_record=True,
                             record_dir=str(record_dir), monitor_id="session")
    monkeypatch.setattr(item, "_fetch_stream_url", lambda: "__STREAMLINK__")
    monkeypatch.setattr(item, "_log", lambda *args: None)
    entered, release = threading.Event(), threading.Event()
    process = SimpleNamespace(stdout=None, exited=False)
    path = Path(item._record_path())

    class Streamlink:
        def __init__(self, command, *, stdout, stderr, encoding):
            assert command == ["streamlink", "https://live.douyin.com/123", "best", "-O"]
            assert stderr == subprocess.DEVNULL and encoding is None
            process.stdout = stdout
            stdout.write(b"0123456789")
            stdout.flush()
            if old_mtime:
                old = time.time() - 120
                os.utime(stdout.name, (old, old))
            entered.set()

        def poll(self):
            if not process.exited:
                assert release.wait(10), "test did not release the streamlink boundary"
                process.stdout.write(b"abcdefghij")
                process.stdout.flush()
                process.exited = True
            return 0

        def wait(self, *args, **kwargs):
            assert process.exited
            return 0

    monkeypatch.setattr(subprocess, "Popen", Streamlink)
    worker = threading.Thread(target=item._recorder, args=("session",), name="test-real-recorder")
    worker.start()
    try:
        assert entered.wait(3), "the real recorder did not open its output"
        assert worker.is_alive() and not process.exited and not process.stdout.closed
        working_path = Path(process.stdout.name)
        assert working_path.read_bytes().endswith(b"0123456789")
        assert completed_media_records(root) == []
        yield SimpleNamespace(item=item, path=path, data_root=record_dir, working_path=working_path,
                              worker=worker, process=process, release=release)
    finally:
        item.stop()
        release.set()
        worker.join(3)
        assert not worker.is_alive(), "the recorder leaked a worker thread"


@pytest.mark.parametrize("surface", ["list", "single", "archive"])
@pytest.mark.parametrize(("reason", "status"), [("removed", "stopped"), ("run_exception:test", "error")])
def test_finalized_monitor_does_not_publish_until_recorder_closes(live_downloads, monkeypatch, reason, status, surface):
    client, root, _ = live_downloads
    with _open_recorder(root, monkeypatch) as recording:
        monitor_registry.monitors["session"] = {
            "live_obj": recording.item, "live_id": "123", "room_url": "https://live.douyin.com/123",
            "enable_record": True, "output_dir": str(recording.data_root), "status": "running",
            "started_at": time.time(), "log_buffer": [],
        }
        # Exercise the real finalizer and durable stopped/error state, while
        # streamlink still owns the ten-byte output through the open file handle.
        server._finalize_monitor("session", reason)
        saved = json.loads(monitor_registry.state_path.read_text(encoding="utf-8"))
        assert saved[0]["status"] == status and saved[0]["stopped_at"]
        assert recording.worker.is_alive() and not recording.process.stdout.closed
        _assert_hidden(client, recording.path, surface)
        recording.release.set()
        recording.worker.join(3)
        assert recording.process.stdout.closed
        _assert_complete(client, recording.path)


@pytest.mark.parametrize("surface", ["list", "single", "archive"])
@pytest.mark.parametrize("old_mtime", [False, True], ids=["recent", "quiet-for-two-minutes"])
def test_running_recording_in_collection_root_stays_private(live_downloads, monkeypatch, old_mtime, surface):
    client, root, _ = live_downloads
    with _open_recorder(root, monkeypatch, overlap=True, old_mtime=old_mtime) as recording:
        monitor_registry.monitors["session"] = {
            "live_obj": recording.item, "live_id": "123", "room_url": "https://live.douyin.com/123",
            "enable_record": True, "output_dir": str(recording.data_root), "status": "running",
        }
        server._save_monitors()
        assert json.loads(monitor_registry.state_path.read_text(encoding="utf-8"))[0]["status"] == "running"
        _assert_hidden(client, recording.path, surface)
        recording.release.set()
        recording.worker.join(3)
        assert recording.process.stdout.closed
        _assert_complete(client, recording.path)


def test_naturally_finished_recorder_is_downloadable_without_monitor_history(live_downloads, monkeypatch):
    client, root, _ = live_downloads
    with _open_recorder(root, monkeypatch) as recording:
        recording.release.set()
        recording.worker.join(3)
        assert not recording.worker.is_alive() and recording.process.stdout.closed
        assert not monitor_registry.state_path.exists()
        _assert_complete(client, recording.path)


@pytest.mark.parametrize("status", ["stopped", "error"])
def test_startup_migrates_old_finished_recordings_before_pruning_history(live_downloads, status):
    client, root, _ = live_downloads
    record_dir = root / "datas" / "legacy_recordings"
    record_dir.mkdir()
    path = record_dir / "123_legacy.flv"
    path.write_bytes(b"0123456789abcdefghij")
    monitor_registry.state_path.write_text(json.dumps([{
        "id": "legacy", "live_id": "123", "status": status, "stopped_at": time.time() - 120,
        "output_dir": str(record_dir),
    }]), encoding="utf-8")
    assert completed_media_records(root) == []
    assert server.cleanup_monitors_on_startup() == 1
    assert json.loads(monitor_registry.state_path.read_text(encoding="utf-8")) == []
    _assert_complete(client, path)


def test_session_manifest_describes_recordings_and_transcripts(tmp_path):
    session_dir = tmp_path / "20261126_120000_123_session"
    (session_dir / "audio").mkdir(parents=True)
    (session_dir / "recording.flv").write_bytes(b"video")
    (session_dir / "transcript.md").write_text("# 文稿", encoding="utf-8")
    info = {
        "id": "session", "watch_id": "", "live_id": "123",
        "started_at": time.time() - 60, "session_dir": str(session_dir),
        "session_meta": {"anchor_nickname": "主播"}, "log_path": str(tmp_path / "live_123_session.jsonl"),
    }
    server._write_session_manifest(
        info, SimpleNamespace(_session_dir=lambda: str(session_dir)),
        {"stopped_at": time.time(), "stop_reason": "offline",
         "transcript_files": [str(session_dir / "transcript.md")]},
        tmp_path / "2026-11-26_12-00-00_主播_直播日志_session.csv",
    )
    manifest = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["live_id"] == "123"
    assert manifest["anchor_nickname"] == "主播"
    assert manifest["record_file"] == "recording.flv"
    assert manifest["audio_dir"] == "audio"
    assert manifest["transcript_files"] == ["transcript.md"]
    assert manifest["stop_reason"] == "offline"


def _cancelled_path_task(tasks, path, monkeypatch):
    # ffprobe is the external boundary; path policy and cancellation stay real.
    monkeypatch.setattr(source_resolver, "probe_media", lambda value: {
        "duration": 1.0, "has_audio": True, "size": Path(value).stat().st_size, "format": "flv"})
    source = {"type": "path", "path": str(path)}
    snapshot = source_resolver.resolve_source(source)
    tasks.create_task(TranscribeTask(task_id="cancelled-source", action="extract_only",
        source={**source, "display_name": snapshot["display_name"]},
        resolved_path=snapshot["resolved_path"], media_size_bytes=snapshot["media_size_bytes"],
        media_duration_sec=snapshot["media_duration_sec"]))
    worker = TranscribeQueueWorker(tasks)
    assert worker.cancel("cancelled-source")
    assert tasks.get_task("cancelled-source").status == "cancelled"
    return snapshot


@pytest.mark.parametrize("surface", ["list", "single", "archive"])
def test_active_recorder_cannot_be_published_by_cancelled_path_task(live_downloads, monkeypatch, surface):
    client, root, tasks = live_downloads
    monkeypatch.setattr(source_resolver, "probe_media", lambda value: {
        "duration": 1.0, "has_audio": True, "size": Path(value).stat().st_size, "format": "flv"})
    with _open_recorder(root, monkeypatch, overlap=True) as recording:
        try:
            _cancelled_path_task(tasks, recording.path, monkeypatch)
        except SourceNotFoundError:
            pass
        # A path snapshot plus a real pending -> cancelling -> cancelled task
        # must not authorize ten bytes that the producer is still extending.
        _assert_hidden(client, recording.path, surface)
        assert not recording.path.exists()
        assert recording.working_path.name == recording.path.name + ".part"
        with pytest.raises(InvalidMediaError):
            source_resolver.resolve_source({"type": "path", "path": str(recording.working_path)})
        recording.release.set()
        recording.worker.join(3)
        snapshot = source_resolver.resolve_source({"type": "path", "path": str(recording.path)})
        assert snapshot["resolved_path"] == str(recording.path.resolve())
        assert snapshot["media_size_bytes"] == 20
        _assert_complete(client, recording.path)


def test_cancelled_old_source_snapshot_sees_only_old_final_until_new_recording_closes(live_downloads, monkeypatch):
    client, root, tasks = live_downloads
    path = root / "datas" / "media_datas" / "123_session.flv"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old-video!")
    old = time.time() - 120
    os.utime(path, (old, old))
    snapshot = _cancelled_path_task(tasks, path, monkeypatch)
    with _open_recorder(root, monkeypatch, overlap=True) as recording:
        assert path.read_bytes() == b"old-video!", "starting a new recorder altered the previous final file"
        assert snapshot["media_size_bytes"] == 10
        response = client.get(f"/api/downloads/files/{_file_id(path)}/download")
        assert response.status_code == 200 and response.content == b"old-video!"
        recording.release.set()
        recording.worker.join(3)
        items = _listing(client)["items"]
        assert sorted(item["name"] for item in items) == sorted([
            "123_session.flv", f"{recording.path.parent.name}.flv",
        ])
        assert path.read_bytes() == b"old-video!"
        new_item = next(item for item in items if item["id"] == _file_id(recording.path))
        assert client.get(new_item["download_url"]).content == b"0123456789abcdefghij"


def test_recorder_waits_for_killed_streamlink_before_publishing(live_downloads, monkeypatch):
    client, root, _ = live_downloads
    record_dir = root / "datas" / "media_datas"
    record_dir.mkdir()
    entered, waiting, release = [threading.Event() for _ in range(3)]
    item = server.DouyinLive("123", None, record_dir=str(record_dir), monitor_id="session")
    final = Path(item._record_path())
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"old-video!")
    monkeypatch.setattr(item, "_fetch_stream_url", lambda: "__STREAMLINK__")
    monkeypatch.setattr(item, "_log", lambda *args: None)
    state = SimpleNamespace(killed=False, exited=False, fd=None)

    class Streamlink:
        def __init__(self, command, *, stdout, **kwargs):
            # A child inherits its own OS handle; closing stdout in the parent
            # does not prove the child has stopped extending the same file.
            state.fd = os.dup(stdout.fileno())
            os.write(state.fd, b"0123456789")

        def poll(self):
            entered.set()
            assert item._stop_event.wait(3)
            return None

        def terminate(self):
            pass

        def kill(self):
            state.killed = True

        def wait(self, timeout=None):
            if not state.killed:
                raise subprocess.TimeoutExpired("streamlink", timeout)
            waiting.set()
            assert release.wait(5)
            os.write(state.fd, b"abcdefghij")
            os.close(state.fd)
            state.fd = None
            state.exited = True
            return -9

    monkeypatch.setattr(subprocess, "Popen", Streamlink)
    worker = threading.Thread(target=item._recorder, args=("session",))
    worker.start()
    try:
        assert entered.wait(3)
        item.stop()
        assert waiting.wait(3)
        assert worker.is_alive() and state.killed and not state.exited
        assert final.read_bytes() == b"old-video!"
        assert final.with_suffix(".flv.part").read_bytes() == b"0123456789"
        assert completed_media_records(root) == []
        release.set()
        worker.join(3)
        assert not worker.is_alive() and state.exited
        _assert_complete(client, final)
    finally:
        item.stop()
        release.set()
        worker.join(3)
        if state.fd is not None:
            os.close(state.fd)


def test_unreapable_streamlink_keeps_part_and_previous_final_private(live_downloads, monkeypatch):
    _, root, _ = live_downloads
    record_dir = root / "datas" / "media_datas"
    record_dir.mkdir()
    item = server.DouyinLive("123", None, record_dir=str(record_dir), monitor_id="session")
    final = Path(item._record_path())
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"old-video!")
    item._stop_event.set()
    monkeypatch.setattr(item, "_fetch_stream_url", lambda: "__STREAMLINK__")
    monkeypatch.setattr(item, "_log", lambda *args: None)
    handles = []

    class Streamlink:
        def __init__(self, command, *, stdout, **kwargs):
            fd = os.dup(stdout.fileno())
            handles.append(fd)
            os.write(fd, b"0123456789")

        def poll(self):
            return 1

        def wait(self, timeout=None):
            raise OSError("cannot confirm process exit")

        def kill(self):
            raise PermissionError("cannot stop process")

    monkeypatch.setattr(subprocess, "Popen", Streamlink)
    try:
        item._recorder("session")
        assert final.read_bytes() == b"old-video!"
        assert final.with_suffix(".flv.part").read_bytes() == b"0123456789"
        assert completed_media_records(root) == []
    finally:
        for fd in handles:
            os.close(fd)


def test_retry_without_stream_url_publishes_only_reaped_closed_part(live_downloads, monkeypatch):
    client, root, _ = live_downloads
    record_dir = root / "datas" / "media_datas"
    item = server.DouyinLive("123", None, record_dir=str(record_dir), monitor_id="session")
    final = Path(item._record_path())
    monkeypatch.setattr(item, "_log", lambda *args: None)
    monkeypatch.setattr(item._stop_event, "wait", lambda timeout: False)
    streams = iter(["__STREAMLINK__", ""])
    state = SimpleNamespace(stdout=None, exited=False)

    def stream_url():
        value = next(streams)
        if not value:
            assert state.exited and state.stdout.closed
            assert not final.exists()
            assert final.with_suffix(".flv.part").read_bytes() == b"0123456789abcdefghij"
            assert completed_media_records(root) == []
        return value

    class Streamlink:
        def __init__(self, command, *, stdout, **kwargs):
            state.stdout = stdout
            stdout.write(b"0123456789abcdefghij")
            stdout.flush()

        def poll(self):
            return 1

        def wait(self, timeout=None):
            state.exited = True
            return 1

    monkeypatch.setattr(item, "_fetch_stream_url", stream_url)
    monkeypatch.setattr(subprocess, "Popen", Streamlink)
    item._recorder("session")
    _assert_complete(client, final)


def test_missing_stream_does_not_publish_stale_part_or_reregister_previous_final(live_downloads, monkeypatch):
    _, root, _ = live_downloads
    record_dir = root / "datas" / "media_datas"
    record_dir.mkdir()
    item = server.DouyinLive("123", None, record_dir=str(record_dir))
    final = Path(item._record_path())
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"old-video!")
    partial = final.with_suffix(".flv.part")
    partial.write_bytes(b"abandoned")
    monkeypatch.setattr(item, "_fetch_stream_url", lambda: "")
    monkeypatch.setattr(item, "_log", lambda *args: None)
    item._recorder("session")
    assert final.read_bytes() == b"old-video!" and partial.read_bytes() == b"abandoned"
    assert completed_media_records(root) == []

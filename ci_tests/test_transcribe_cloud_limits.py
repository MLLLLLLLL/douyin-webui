# coding: utf-8
"""T4：媒体时长未知时，runner 在提取音频后以真实 WAV 时长做云端成本上限二次校验；
上限常量由 services/transcribe/limits.py 统一提供，API / 工作流 / runner 三处共用。"""

from __future__ import annotations

import threading
import types
from pathlib import Path
from unittest import mock

import pytest

from services.asr.pcm_chunk import BYTES_PER_SECOND, build_wav
from services.transcribe import limits, runner
from services.transcribe.media_tools import wav_duration_from_bytes
from services.transcribe.models import TranscribeTask
from services.transcribe.store import TranscribeTaskStore


class _Seg:
    def __init__(self, start: float, end: float, text: str):
        self.start, self.end, self.text = start, end, text


class FakeEngine:
    def __init__(self, segments):
        self.segments = segments
        self.calls = 0

    def transcribe_file(self, path, high_precision=True, **kwargs):
        self.calls += 1
        return iter(self.segments)

    def close(self):
        pass


def _make_task(task_id: str, engine: str = "mimo_asr") -> TranscribeTask:
    t = TranscribeTask(task_id=task_id, status="pending")
    t.created_at = t.updated_at = "2026-09-11T00:00:00+08:00"
    t.resolved_path = "E:/media/long.mp4"
    t.requested_engine = engine
    t.media_duration_sec = None   # 创建期 ffprobe 未拿到时长 → API 层第一次校验被跳过
    t.media_size_bytes = 1024
    t.source = {"type": "path", "display_name": "long.mp4"}
    return t


def _patch_extract(monkeypatch, *, wav_seconds: float, probe=None) -> None:
    """mock 提取：产出头部合法、数据为零填充的 16kHz/16bit/mono WAV（真实 2h WAV ≈ 230MB，
    因此测试把上限 monkeypatch 到 5 秒、用 6 秒 WAV 触发）。"""

    def fake_extract_audio(input_path, output_path, progress_cb=None, cancel_event=None,
                           duration=None, register_proc=None):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(build_wav(b"\x00" * int(wav_seconds * BYTES_PER_SECOND)))
        if progress_cb is not None:
            progress_cb(1.0)

    monkeypatch.setattr(runner, "extract_audio", fake_extract_audio)
    monkeypatch.setattr(runner, "estimate_wav_bytes", lambda duration: 1000)
    # 时长未知时 runner 按 1GB 固定门槛做磁盘预算：mock 掉避免受测试机剩余空间影响
    monkeypatch.setattr(runner.shutil, "disk_usage", lambda _p: types.SimpleNamespace(free=10 * 1024 ** 4))
    monkeypatch.setattr(runner, "probe_media", probe or (lambda path: {"duration": wav_seconds}))


def _forbid_engine(monkeypatch) -> None:
    def _no_engine(*args, **kwargs):
        raise AssertionError("超限任务不应解析/调用云端引擎")

    monkeypatch.setattr(runner, "resolve_engine", _no_engine)


def test_wav_duration_from_bytes_is_inverse_of_estimate():
    assert wav_duration_from_bytes(None) is None
    assert wav_duration_from_bytes(44) is None
    assert wav_duration_from_bytes(44 + 6 * BYTES_PER_SECOND) == pytest.approx(6.0)


def test_unknown_duration_over_limit_fails_without_touching_cloud(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "CLOUD_MAX_DURATION_SEC", 5.0)
    store = TranscribeTaskStore(root=tmp_path)
    _patch_extract(monkeypatch, wav_seconds=6.0)
    _forbid_engine(monkeypatch)
    store.create_task(_make_task("t_cloud_long"))

    with mock.patch("requests.post", side_effect=AssertionError("不应发起云端请求")) as post:
        runner.run_task("t_cloud_long", threading.Event(), store)

    t = store.get_task("t_cloud_long")
    assert t.status == "failed"
    assert t.error["code"] == "media_too_long"
    assert "仅支持" in t.error["message"]
    assert t.media_duration_sec == pytest.approx(6.0)
    assert post.call_count == 0
    assert not (tmp_path / "t_cloud_long" / "audio.wav").exists()  # 失败路径清理中间产物


def test_probe_failure_falls_back_to_wav_size_for_limit_check(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "CLOUD_MAX_DURATION_SEC", 5.0)
    store = TranscribeTaskStore(root=tmp_path)

    def broken_probe(path):
        raise RuntimeError("ffprobe unavailable")

    _patch_extract(monkeypatch, wav_seconds=6.0, probe=broken_probe)
    _forbid_engine(monkeypatch)
    store.create_task(_make_task("t_cloud_probe"))

    runner.run_task("t_cloud_probe", threading.Event(), store)

    t = store.get_task("t_cloud_probe")
    assert t.status == "failed"
    assert t.error["code"] == "media_too_long"
    assert t.media_duration_sec == pytest.approx(6.0)  # 由 WAV 字节数反推补全


def test_within_limit_proceeds_to_cloud_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "CLOUD_MAX_DURATION_SEC", 5.0)
    store = TranscribeTaskStore(root=tmp_path)
    _patch_extract(monkeypatch, wav_seconds=4.0)
    engine = FakeEngine([_Seg(0.0, 1.0, "在上限内")])
    monkeypatch.setattr(runner, "resolve_engine", lambda *a, **k: ("mimo_asr", engine))
    store.create_task(_make_task("t_cloud_ok"))

    runner.run_task("t_cloud_ok", threading.Event(), store)

    t = store.get_task("t_cloud_ok")
    assert t.status == "done"
    assert t.records_count == 1
    assert engine.calls == 1


def test_local_engine_is_not_subject_to_cloud_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "CLOUD_MAX_DURATION_SEC", 5.0)
    store = TranscribeTaskStore(root=tmp_path)
    _patch_extract(monkeypatch, wav_seconds=6.0)
    engine = FakeEngine([_Seg(0.0, 1.0, "本地引擎不限时长")])
    monkeypatch.setattr(runner, "resolve_engine", lambda *a, **k: ("sherpa", engine))
    store.create_task(_make_task("t_local_long", engine="sherpa"))

    runner.run_task("t_local_long", threading.Event(), store)

    assert store.get_task("t_local_long").status == "done"


def test_workflow_dispatch_uses_shared_limit(tmp_path, monkeypatch):
    from services.transcribe.workflow_models import (
        ManifestItemStatus,
        TranscribeWorkflow,
        WorkflowManifestItem,
    )
    from services.transcribe.workflow_runner import WorkflowRunner
    from services.transcribe.workflow_store import WorkflowStore

    monkeypatch.setattr(limits, "CLOUD_MAX_DURATION_SEC", 5.0)
    download_dir = tmp_path / "downloads"
    (download_dir / "media_datas").mkdir(parents=True)
    (download_dir / "media_datas" / "a.mp4").write_bytes(b"media")
    workflow_store = WorkflowStore(root=tmp_path / "workflows")
    task_store = TranscribeTaskStore(root=tmp_path / "tasks")
    workflow_store.create_workflow(TranscribeWorkflow(
        workflow_id="w_limit", source_type="single_work",
        source_url="https://www.douyin.com/video/1",
        download_dir=str(download_dir), requested_engine="mimo_asr",
    ))
    workflow_store.upsert_manifest_item("w_limit", WorkflowManifestItem(
        item_id="long", aweme_id="long", status=ManifestItemStatus.DOWNLOADED.value,
        relative_path="media_datas/a.mp4", size_bytes=5, duration_sec=6.0,
    ))

    class _Worker:
        def __init__(self):
            self.submitted = []

        def submit(self, task_id):
            self.submitted.append(task_id)

    worker = _Worker()
    wf_runner = WorkflowRunner(workflow_store, task_store, worker, adapter=None)

    assert wf_runner.create_child_task("w_limit", "long") is None
    item = workflow_store.get_manifest_item("w_limit", "long")
    assert item.status == ManifestItemStatus.FAILED.value
    assert item.error_code == "cloud_input_too_large"
    assert worker.submitted == []


def test_api_create_rejects_over_limit_with_shared_constant(monkeypatch):
    from fastapi.testclient import TestClient

    import web_server
    from utils.auth import require_auth

    monkeypatch.setattr(limits, "CLOUD_MAX_DURATION_SEC", 5.0)
    caps = {
        "ffmpeg_available": True, "ffprobe_available": True, "recommended_engine": "sherpa",
        "engines": {"sherpa": {"ready": True, "reason": ""}, "mimo": {"ready": True, "reason": ""}},
        "cloud_media_available": False,
    }
    monkeypatch.setattr("services.transcribe.engine_factory.get_engine_capabilities", lambda: caps)
    monkeypatch.setattr("services.transcribe.source_resolver.resolve_source", lambda source: {
        "resolved_path": "E:/media/long.mp4", "display_name": "long.mp4",
        "media_duration_sec": 6.0, "media_size_bytes": 1000,
    })

    async def _allow_auth():
        return True

    web_server.app.dependency_overrides[require_auth] = _allow_auth
    try:
        client = TestClient(web_server.app)  # 不用 with：不触发 lifespan（不启动真实 worker）
        resp = client.post("/api/transcribe/tasks", json={
            "source": {"type": "path", "path": str(web_server.PROJECT_ROOT / "datas" / "long.mp4")},
            "extractor": "local", "engine": "mimo_asr", "cloud_privacy_confirmed": True,
        })
    finally:
        web_server.app.dependency_overrides.pop(require_auth, None)

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "media_too_long"

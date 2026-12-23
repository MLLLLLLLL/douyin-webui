# coding: utf-8
"""回归：中等优先级修复（CSP 字体、选择器边界、进度删除、合并容错、ffmpeg 查找）。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import web_server
from services.collect import progress_registry
from services.asr.base import TranscriptSegment
from services.asr.merger import TranscriptMerger
from utils import ffmpeg as ffmpeg_module


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DOUYIN_GET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    monkeypatch.setenv("DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH", "1")
    return TestClient(web_server.app)


def _request(client_host: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "client": (client_host, 12345),
            "query_string": b"",
        }
    )


def test_picker_helper_rejects_remote_client():
    from api.common import require_local_picker_client

    with pytest.raises(Exception) as exc:
        require_local_picker_client(_request("10.1.2.3"))
    assert getattr(exc.value, "status_code", None) == 403
    require_local_picker_client(_request("127.0.0.1"))
    require_local_picker_client(_request("testclient"))


def test_csp_allows_the_configured_font_origins(client):
    response = client.get("/api/live/monitors")
    assert response.status_code == 200
    csp = response.headers["content-security-policy"]
    assert "https://fonts.googleapis.com" in csp
    assert "https://fonts.gstatic.com" in csp


def test_running_progress_entry_cannot_be_deleted(client):
    progress_registry.clear()
    try:
        progress_registry.register("running-1", "deep", "target")
        response = client.delete("/api/progress/collections/running-1")
        assert response.status_code == 409
        assert "running-1" in progress_registry.COLLECTION_PROGRESS

        progress_registry.update("running-1", status="completed")
        assert client.delete("/api/progress/collections/running-1").status_code == 200
        assert "running-1" not in progress_registry.COLLECTION_PROGRESS
    finally:
        progress_registry.clear()


def test_merger_skips_truncated_line(tmp_path):
    path = tmp_path / "live_x.jsonl"
    record = {
        "entry_id": "a",
        "message_action": "消息",
        "message_content": "hi",
        "timestamp": "2026-11-25T00:00:00",
    }
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n" + '{"broken": \n', encoding="utf-8")

    assert TranscriptMerger.merge(str(path), "x", [], 0.0) == {
        "matched": 0, "appended": 0, "filtered": 0,
    }


def test_merger_rewrites_atomically_without_temp_residue(tmp_path):
    path = tmp_path / "live_x.jsonl"
    record = {
        "entry_id": "a",
        "monitor_id": "x",
        "message_action": "语音",
        "message_content": "old",
        "start_offset": 0.0,
        "duration": 2.0,
        "draft_flag": True,
    }
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")

    result = TranscriptMerger.merge(
        str(path), "x", [TranscriptSegment(start=0.0, end=2.0, text="new", confidence=0.9)], 0.0
    )

    assert result["matched"] == 1
    assert "new" in path.read_text(encoding="utf-8")
    assert list(tmp_path.glob("*.tmp")) == []


def test_find_ffmpeg_finds_bundled_windows_binary(monkeypatch, tmp_path):
    bundled = tmp_path / "bin"
    bundled.mkdir()
    (bundled / "ffmpeg.exe").write_bytes(b"")
    monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(ffmpeg_module, "_BUNDLED_BIN_DIR", bundled)

    assert ffmpeg_module.find_ffmpeg() == str(bundled / "ffmpeg.exe")

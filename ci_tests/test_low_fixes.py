# coding: utf-8
"""回归：低优先级修复（流地址协议、文稿原子写、GET 同源、后台任务引用）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import web_server
from douyin_get.douyin.stream_urls import _parse_map
from dy_live.transcript_writers import write_transcripts


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DOUYIN_GET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    monkeypatch.setenv("DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH", "1")
    monkeypatch.delenv("DOUYIN_GET_PUBLIC_ORIGIN", raising=False)
    return TestClient(web_server.app)


def test_stream_url_map_rejects_non_http_schemes():
    parsed = _parse_map(
        '{"FULL_HD1": "file:///etc/passwd", "SD1": "concat:x|y", "HD1": "https://cdn.example/live.flv"}'
    )
    assert parsed == {"HD1": "https://cdn.example/live.flv"}


def test_write_transcripts_replaces_files_without_temp_residue(tmp_path):
    records = [
        {
            "timestamp": "2026-11-25T10:00:00",
            "start_offset": 0.0,
            "duration": 2.0,
            "message_content": "你好",
            "confidence": 0.9,
            "draft_flag": False,
            "engine": "local",
        }
    ]
    meta = {"room_name": "room", "date": "2026-11-25", "engine": "local", "mode": "realtime"}

    paths = write_transcripts(str(tmp_path), records, meta)

    assert all(Path(path).is_file() for path in paths)
    srt = Path(paths[2]).read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:02,000" in srt
    assert "你好" in srt
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp")] == []


def test_cross_site_get_is_rejected_when_auth_is_bypassed(client):
    assert client.get("/api/live/monitors").status_code == 200

    cross_origin = client.get("/api/live/monitors", headers={"Origin": "https://evil.example"})
    assert cross_origin.status_code == 403

    cross_site = client.get("/api/live/monitors", headers={"Sec-Fetch-Site": "cross-site"})
    assert cross_site.status_code == 403


def test_background_task_is_retained_until_completion():
    from api import asr as asr_api

    async def scenario():
        async def work():
            await asyncio.sleep(0)

        task = asyncio.create_task(work())
        asr_api._track_background_task(task)
        assert task in asr_api._BACKGROUND_TASKS
        await task
        await asyncio.sleep(0)
        assert task not in asr_api._BACKGROUND_TASKS

    asyncio.run(scenario())

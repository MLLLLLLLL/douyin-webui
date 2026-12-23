# coding: utf-8
"""T6 回归：草稿上传 Content-Length 预检 + 写盘实际字节二次限额。"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

from utils.app_paths import get_runtime_root
from api.transcribe import _write_upload_limited
from web_server import app

_URL = "/api/transcribe/upload-draft"


def _draft_files() -> set[str]:
    drafts = get_runtime_root() / "datas" / "transcribe" / "drafts"
    return {p.name for p in drafts.glob("draft_*")} if drafts.is_dir() else set()


def test_oversize_declared_length_rejected_before_body(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_MAX_UPLOAD_BYTES", "8")
    before = _draft_files()
    # 实际只发 1 字节、Content-Length 伪造为 9：中间件必须只看声明长度且不解析 body
    response = TestClient(app).post(
        _URL,
        content=b"x",
        headers={"Content-Length": "9", "Content-Type": "multipart/form-data; boundary=ci"},
    )
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "upload_too_large"
    assert response.headers.get("connection") == "close"
    assert _draft_files() == before


def test_missing_content_length_is_411():
    def _chunks():
        yield b"x"

    response = TestClient(app).post(_URL, content=_chunks())  # httpx 走 chunked，不带 Content-Length
    assert response.status_code == 411
    assert response.json()["detail"]["code"] == "length_required"
    assert response.headers.get("connection") == "close"


def test_invalid_content_length_is_400():
    response = TestClient(app).post(_URL, content=b"x", headers={"Content-Length": "abc"})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_content_length"


def test_within_limit_multipart_still_reaches_endpoint(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_MAX_UPLOAD_BYTES", str(1024 * 1024))
    response = TestClient(app).post(_URL, files={"file": ("clip.mp4", b"0123456789", "video/mp4")})
    assert response.status_code == 200
    saved = Path(response.json()["data"]["path"])
    try:
        assert saved.is_file()
        assert saved.read_bytes() == b"0123456789"
    finally:
        saved.unlink(missing_ok=True)


@pytest.mark.parametrize(("disabled", "expected"), [("1", False), ("true", False), ("0", True), ("", True)])
def test_capabilities_report_media_upload_availability(monkeypatch, disabled, expected):
    monkeypatch.setenv("DOUYIN_GET_DISABLE_MEDIA_UPLOAD", disabled)
    response = TestClient(app).get("/api/transcribe/capabilities")
    assert response.status_code == 200
    assert response.json()["data"]["media_upload_enabled"] is expected


def test_guard_only_applies_to_upload_route(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_MAX_UPLOAD_BYTES", "1")
    # JSON 体远大于 1 字节；若守卫误伤其它路由会返回 413，这里应是路径校验的 400
    response = TestClient(app).post("/api/transcribe/tasks", json={"source": {"type": "path", "path": "x"}})
    assert response.status_code not in (411, 413)


def _spoofed_upload(payload: bytes) -> UploadFile:
    return UploadFile(file=io.BytesIO(payload), filename="clip.mp4")


def test_write_upload_limited_oversize_raises_413_and_removes_dest(tmp_path):
    dest = tmp_path / "oversize.bin"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_write_upload_limited(_spoofed_upload(b"0123456789"), dest, 8))
    assert exc.value.status_code == 413
    assert exc.value.detail["code"] == "upload_too_large"
    assert not dest.exists()


def test_write_upload_limited_within_limit_writes_exact_bytes(tmp_path):
    dest = tmp_path / "ok.bin"
    payload = b"0123456789"
    written = asyncio.run(_write_upload_limited(_spoofed_upload(payload), dest, 10))
    assert written == 10
    assert dest.is_file()
    assert dest.read_bytes() == payload

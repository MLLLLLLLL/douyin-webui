# coding: utf-8
"""回归：全局请求体上限必须在框架解析请求体之前生效。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from web_server import app

_ENDPOINT = "/api/settings/save-export"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DOUYIN_GET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    return TestClient(app)


def test_oversized_json_body_is_rejected_before_parsing(monkeypatch, client):
    monkeypatch.setenv("DOUYIN_GET_MAX_REQUEST_BODY_BYTES", "1024")
    response = client.post(
        _ENDPOINT,
        json={"filename": "a.csv", "content": "x" * 4096},
    )
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "request_too_large"


def test_small_json_body_is_not_blocked(monkeypatch, client):
    monkeypatch.setenv("DOUYIN_GET_MAX_REQUEST_BODY_BYTES", "1024")
    response = client.post(_ENDPOINT, json={"filename": "a.csv", "content": "ok"})
    assert response.status_code == 200
    assert response.json()["data"]["saved_path"].endswith("a.csv")


def test_chunked_body_without_length_is_rejected(monkeypatch, client):
    monkeypatch.setenv("DOUYIN_GET_MAX_REQUEST_BODY_BYTES", "1024")

    def body():
        yield b'{"filename": "a.csv", "content": "'
        yield b"x" * 32
        yield b'"}'

    response = client.post(_ENDPOINT, content=body())
    assert response.status_code == 411
    assert response.json()["detail"]["code"] == "length_required"


def test_draft_upload_keeps_its_own_larger_limit(monkeypatch, client):
    monkeypatch.setenv("DOUYIN_GET_MAX_REQUEST_BODY_BYTES", "1024")
    response = client.post(
        "/api/transcribe/upload-draft",
        files={"file": ("draft.mp4", b"x" * 4096, "video/mp4")},
    )
    assert response.status_code == 200
    assert response.json()["data"]["size"] == 4096

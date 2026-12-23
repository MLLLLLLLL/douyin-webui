# coding: utf-8
"""T3 回归：访问密钥含非 ASCII 字符时，认证比较不再抛 TypeError（500）。

说明：浏览器 fetch 拒绝非 ISO-8859-1 的请求头值，非 ASCII 密钥无法从前端发送；
本任务的目标是消除 500（错误令牌稳定得到 403），正确匹配在依赖函数层面验证。
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

from utils.auth import require_auth
from web_server import app

_CN_KEY = "密钥-中文-access-key-2026"  # 含非 ASCII 字符，长度 21 ≥ 16


def _force_auth(monkeypatch, key: str) -> None:
    monkeypatch.setenv("DOUYIN_GET_HOST", "0.0.0.0")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", key)
    monkeypatch.setenv("DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH", "")
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "")


def _call(token: str) -> bool:
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    # require_auth 的 request 参数在函数体内未使用，直接传 None
    return asyncio.run(require_auth(request=None, credentials=creds))


def test_non_ascii_key_matches_when_token_equal(monkeypatch):
    _force_auth(monkeypatch, _CN_KEY)
    assert _call(_CN_KEY) is True


def test_non_ascii_key_wrong_token_is_403_not_typeerror(monkeypatch):
    _force_auth(monkeypatch, _CN_KEY)
    with pytest.raises(HTTPException) as exc:
        _call("wrong-ascii-token")
    assert exc.value.status_code == 403


def test_http_wrong_token_against_non_ascii_key_is_403_not_500(monkeypatch):
    _force_auth(monkeypatch, _CN_KEY)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/api/live/monitors", headers={"Authorization": "Bearer wrong-ascii-token"})
    assert response.status_code == 403
    assert response.json()["detail"] == "Invalid access key"

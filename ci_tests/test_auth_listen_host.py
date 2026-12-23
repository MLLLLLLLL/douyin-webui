# coding: utf-8
"""T2 回归：空白 DOUYIN_GET_HOST 统一回退 127.0.0.1，空串不再被视为本机。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from utils import auth as auth_mod
from web_server import _validate_listen_args, app

_VALID_KEY = "ci-test-access-key-0123456789"


def _clear_auth_env(monkeypatch):
    for name in ("DOUYIN_GET_ACCESS_KEY", "DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH", "DOUYIN_GET_FORCE_AUTH"):
        monkeypatch.setenv(name, "")


def test_empty_string_is_not_a_localhost_address():
    assert "" not in auth_mod._LOCALHOST_ADDRS


@pytest.mark.parametrize("raw", ["", "   ", "\t"])
def test_blank_host_falls_back_to_loopback(monkeypatch, raw):
    monkeypatch.setenv("DOUYIN_GET_HOST", raw)
    assert auth_mod.get_listen_host() == "127.0.0.1"
    assert auth_mod.is_localhost_deployment() is True


def test_unset_host_defaults_to_loopback(monkeypatch):
    monkeypatch.delenv("DOUYIN_GET_HOST", raising=False)
    assert auth_mod.get_listen_host() == "127.0.0.1"


def test_validate_listen_args_treats_blank_env_as_loopback(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_HOST", "")
    monkeypatch.setenv("DOUYIN_GET_PORT", "8000")
    _validate_listen_args(["--host", "127.0.0.1", "--port", "8000"])  # 不应抛出
    with pytest.raises(RuntimeError, match="DOUYIN_GET_HOST"):
        _validate_listen_args(["--host", "0.0.0.0"])


def test_external_host_without_key_requires_auth_and_refuses_startup(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_HOST", "0.0.0.0")
    _clear_auth_env(monkeypatch)
    assert auth_mod._auth_required() is True
    with pytest.raises(RuntimeError, match="Unsafe web server startup configuration"):
        auth_mod.verify_startup_safety()
    with pytest.raises(RuntimeError):
        with TestClient(app):  # lifespan 内 verify_startup_safety 同样拒绝
            pass


def test_external_host_with_key_rejects_anonymous_request(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_HOST", "0.0.0.0")
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", _VALID_KEY)
    response = TestClient(app).get("/api/live/monitors")
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"

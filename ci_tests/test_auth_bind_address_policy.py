# coding: utf-8
"""回归：认证策略必须跟随实际绑定地址，环境变量启动不能绕过本机免认证判定。"""

from __future__ import annotations

import sys

import pytest
from starlette.requests import Request

from utils import auth as auth_mod

_VALID_KEY = "ci-bind-policy-key-0123456789"


def _request(server, method: str = "GET") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/",
            "headers": [],
            "server": server,
            "query_string": b"",
        }
    )


def _clear_auth_env(monkeypatch) -> None:
    for name in (
        "DOUYIN_GET_ACCESS_KEY",
        "DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH",
        "DOUYIN_GET_FORCE_AUTH",
        "UVICORN_HOST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")


@pytest.mark.parametrize(
    "server",
    [("0.0.0.0", 8000), ("::", 8000), ("192.168.1.9", 8000), ("10.0.0.2", 8000)],
)
def test_network_bound_request_requires_auth_without_key(monkeypatch, server):
    _clear_auth_env(monkeypatch)
    assert auth_mod._auth_required(_request(server)) is True


def test_loopback_and_test_transport_keep_local_bypass(monkeypatch):
    _clear_auth_env(monkeypatch)
    assert auth_mod._auth_required(_request(("127.0.0.1", 8000))) is False
    assert auth_mod._auth_required(_request(("testserver", 80))) is False


def test_uvicorn_host_env_cannot_bypass_startup_guard(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("UVICORN_HOST", "0.0.0.0")
    with pytest.raises(RuntimeError, match="Unsafe web server startup configuration"):
        auth_mod.verify_startup_safety()


@pytest.mark.parametrize(
    "argv",
    [["--host", "0.0.0.0"], ["--bind", "0.0.0.0:8000"], ["-b", "::"], ["--bind=0.0.0.0:8000"]],
)
def test_bind_flags_require_auth_at_startup(monkeypatch, argv):
    _clear_auth_env(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["web_server.py", *argv])
    with pytest.raises(RuntimeError, match="Unsafe web server startup configuration"):
        auth_mod.verify_startup_safety()


def test_unix_socket_bind_is_not_treated_as_network():
    assert auth_mod._declared_startup_hosts(["--bind", "unix:/tmp/douyin-get.sock"]) == []


def test_external_bind_with_key_starts(monkeypatch):
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("UVICORN_HOST", "0.0.0.0")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", _VALID_KEY)
    auth_mod.verify_startup_safety()  # 配了密钥即可启动

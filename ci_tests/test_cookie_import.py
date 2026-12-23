"""服务器 Cookie 导入、认证边界及无桌面登录回归；只使用隔离的假凭证。"""

import json
import os

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from cookie import get_douyin_cookie as cookies
from douyin_get.core.config import load_runtime_config
from utils import auth
from web_server import app

PASSWORD = "cookie-import-test-password"
HEADERS = {"Authorization": f"Bearer {PASSWORD}"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    env_path = tmp_path / "secrets" / ".env"
    monkeypatch.setattr(cookies, "ENV_PATH", env_path)
    monkeypatch.setattr(cookies, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(cookies, "restrict_private_path", lambda *args, **kwargs: None)
    monkeypatch.setenv("DOUYIN_GET_ENV_PATH", str(env_path))
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", PASSWORD)
    monkeypatch.setenv("DOUYIN_GET_PUBLIC_ORIGIN", "https://testserver")
    monkeypatch.setenv("DY_COOKIES", "sessionid=old-main")
    monkeypatch.setenv("DY_LIVE_COOKIES", "sessionid=old-live")
    auth._sessions.clear()
    auth._login_attempts.clear()
    with TestClient(app, base_url="https://testserver") as instance:
        yield instance
    auth._sessions.clear()
    auth._login_attempts.clear()


def test_import_persists_both_sites_and_updates_runtime_without_echo(client):
    main = "sessionid=private-main-marker; token=abc=="
    live = "sessionid=private-live-marker; ttwid=live-token"
    response = client.post("/api/cookie/import", json={
        "dy_cookies": "Cookie: " + main + ";", "dy_live_cookies": live,
    }, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["data"] == {"status": "imported"}
    assert dotenv_values(cookies.ENV_PATH) == {"DY_COOKIES": main, "DY_LIVE_COOKIES": live}
    cfg = load_runtime_config()
    assert (cfg.dy_cookies, cfg.dy_live_cookies) == (main, live)
    info = client.get("/api/cookie/list", headers=HEADERS)
    assert info.status_code == 200
    assert info.json()["data"]["dy_cookie_count"] == 2
    assert info.json()["data"]["dy_live_cookie_count"] == 2
    assert "private-main-marker" not in info.text + response.text
    assert "private-live-marker" not in info.text + response.text
    assert all("value" not in item for item in info.json()["data"]["cookies"])


def test_import_one_site_preserves_other_and_supports_live_only(client, monkeypatch):
    response = client.post("/api/cookie/import", json={"dy_cookies": "sessionid=new-main"}, headers=HEADERS)
    assert response.status_code == 200
    assert os.environ["DY_LIVE_COOKIES"] == "sessionid=old-live"
    monkeypatch.setenv("DY_COOKIES", "")
    response = client.post("/api/cookie/import", json={"dy_live_cookies": "sessionid=only-live"}, headers=HEADERS)
    assert response.status_code == 200
    info = client.get("/api/cookie/list", headers=HEADERS).json()["data"]
    assert info["dy_cookie_count"] == 0 and info["dy_live_cookie_count"] == 1
    assert cookies.get_cookie_status()["available"] is True


@pytest.mark.parametrize("payload", [
    [], {}, {"dy_cookies": 123}, {"dy_cookies": "x" * 32769},
    {"dy_cookies": "private-invalid-marker"},
    {"dy_cookies": "sessionid=private-invalid-marker\nINJECTED=1"},
    {"dy_cookies": "sessionid=private-invalid-marker\r\nX-Header: value"},
    {"dy_cookies": "sessionid=private-invalid-marker\x00"},
    {"dy_cookies": "sessionid=中文"}, {"dy_cookies": "sessionid=\ud800"},
    {"dy_cookies": "sessionid=private-invalid-marker", "dy_live_cookies": "bad=value with spaces"},
])
def test_invalid_import_keeps_previous_values_and_redacts_input(client, payload, caplog):
    response = client.post("/api/cookie/import", content=json.dumps(payload), headers=HEADERS)
    assert response.status_code == 400
    assert "private-invalid-marker" not in response.text + caplog.text
    assert os.environ["DY_COOKIES"] == "sessionid=old-main"
    assert not cookies.ENV_PATH.exists()


@pytest.mark.parametrize("body, status", [(b"{", 400), (b"[" * 2000, 400), (b"x" * 131073, 413)],
                         ids=["invalid-json", "deep-json", "oversized"])
def test_invalid_or_oversized_body(client, body, status):
    assert client.post("/api/cookie/import", content=body, headers=HEADERS).status_code == status
    assert not cookies.ENV_PATH.exists()


def test_import_requires_auth_and_cookie_session_requires_same_origin(client):
    payload = {"dy_cookies": "sessionid=test-value"}
    assert client.post("/api/cookie/import", json=payload).status_code == 401
    origin = {"Origin": "https://testserver"}
    assert client.post("/auth/login", json={"password": PASSWORD}, headers=origin).status_code == 200
    for headers in ({}, {"Origin": "https://evil.example"}):
        assert client.post("/api/cookie/import", json=payload, headers=headers).status_code == 403
    assert not cookies.ENV_PATH.exists()
    assert client.post("/api/cookie/import", json=payload, headers=origin).status_code == 200


@pytest.mark.parametrize("path", ["/api/cookie/login", "/api/cookie/refresh"])
def test_server_browser_login_returns_actionable_error_without_starting_browser(client, monkeypatch, path):
    def unexpected_browser():
        pytest.fail("server must not launch a browser")
    monkeypatch.setattr(cookies, "sync_playwright", unexpected_browser)
    info = client.get("/api/cookie/list", headers=HEADERS).json()["data"]
    assert info["browser_login_available"] is False
    response = client.post(path, headers=HEADERS)
    assert response.status_code == 409
    assert "导入 Cookie" in response.json()["detail"]


def test_headless_detection_and_local_login_compatibility(client, monkeypatch):
    monkeypatch.delenv("DOUYIN_GET_PUBLIC_ORIGIN")
    monkeypatch.setattr(cookies.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert "图形桌面" in cookies.browser_login_unavailable_reason()
    monkeypatch.setenv("DISPLAY", ":99")
    assert cookies.browser_login_unavailable_reason() == ""
    monkeypatch.setattr(cookies, "capture_cookies", lambda **kwargs: ("a=1; b=2", "c=3", cookies.OUTPUT_DIR / "test.json"))
    response = client.post("/api/cookie/login", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["data"]["cookie_count"] == 2


@pytest.mark.parametrize("origin,available", [
    ("http://127.0.0.1:8041", True),
    ("https://localhost:49173", True),
    ("http://[::1]:8041", True),
    ("https://remote.example.invalid", False),
    ("http://127.0.0.1.remote.example.invalid", False),
    ("http://localhost@remote.example.invalid", False),
    ("http://[invalid", False),
])
def test_browser_login_distinguishes_loopback_origin_from_remote(client, monkeypatch, origin, available):
    monkeypatch.setenv("DOUYIN_GET_PUBLIC_ORIGIN", origin)
    monkeypatch.setenv("DISPLAY", ":99")
    info = client.get("/api/cookie/list", headers=HEADERS)
    assert info.status_code == 200
    assert info.json()["data"]["browser_login_available"] is available


def test_loopback_origin_still_requires_graphical_session(client, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_PUBLIC_ORIGIN", "http://127.0.0.1:8041")
    monkeypatch.setattr(cookies.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert "图形桌面" in cookies.browser_login_unavailable_reason()


def test_import_does_not_reuse_old_snapshot_expiry(client):
    snapshot = {"www_cookie_items": [{"name": "sessionid", "value": "old-main", "expires": 1800000000}]}
    (cookies.OUTPUT_DIR / "douyin_cookies_test.json").write_text(json.dumps(snapshot), encoding="utf-8")
    assert client.get("/api/cookie/list", headers=HEADERS).json()["data"]["expiry"] != "未知"
    assert client.post("/api/cookie/import", json={"dy_cookies": "sessionid=new-main"}, headers=HEADERS).status_code == 200
    assert client.get("/api/cookie/list", headers=HEADERS).json()["data"]["expiry"] == "未知"

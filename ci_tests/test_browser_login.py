"""浏览器密码登录的入口保护、会话生命周期及请求边界回归。"""

import time

import pytest
from fastapi.testclient import TestClient

from utils import auth
from web_server import app

PASSWORD = "test-browser-login-password"
ORIGIN = {"Origin": "https://testserver"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", PASSWORD)
    monkeypatch.delenv("DOUYIN_GET_PUBLIC_ORIGIN", raising=False)
    auth._sessions.clear()
    auth._login_attempts.clear()
    client = TestClient(app, base_url="https://testserver")
    yield client
    client.close()
    auth._sessions.clear()
    auth._login_attempts.clear()


def sign_in(client, password=PASSWORD):
    return client.post("/auth/login", json={"password": password}, headers=ORIGIN)


def assert_login_page(response):
    assert 'id="root"' in response.text
    assert "/static/react/assets/login-" in response.text
    assert "/static/react/assets/main-" not in response.text
    assert "/static/app.js" not in response.text


def assert_console_page(response):
    assert "/static/react/assets/main-" in response.text
    assert "/static/react/assets/login-" not in response.text


def test_anonymous_cannot_open_console_or_api(client):
    for path in ("/", "/login"):
        response = client.get(path)
        assert response.status_code == 200
        assert_login_page(response)
        assert "no-store" in response.headers["cache-control"]
    for path in ("/auth/session", "/api/live/monitors", "/api/history/stats", "/docs", "/openapi.json"):
        assert client.get(path).status_code == 401
    assert client.get("/static/react/login.html").status_code == 200
    assert client.get("/static/Live_pb2.py").status_code == 404
    legacy = client.get("/legacy", follow_redirects=False)
    assert legacy.status_code == 308
    assert legacy.headers["location"] == "/"


def test_login_cookie_api_and_logout_revocation(client):
    bad = sign_in(client, "wrong-password")
    assert bad.status_code == 401
    assert auth.SESSION_COOKIE not in client.cookies
    response = sign_in(client)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=43200"))
    assert PASSWORD not in cookie + response.text
    assert_console_page(client.get("/"))
    assert "/static/react/assets/main-" in client.get("/static/react/index.html").text
    legacy = client.get("/legacy", follow_redirects=False)
    assert legacy.status_code == 308
    assert legacy.headers["location"] == "/"
    assert client.get("/auth/session").json() == {"required": True}
    assert client.get("/api/live/monitors").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/login", follow_redirects=False).status_code == 303
    # 缺少业务字段会返回 422，证明同源 Cookie POST 已通过认证。
    assert client.post("/api/live/add", json={}, headers=ORIGIN).status_code == 422
    old_cookie = client.cookies.get(auth.SESSION_COOKIE)
    assert client.post("/auth/logout", headers=ORIGIN).status_code == 200
    assert auth.SESSION_COOKIE not in client.cookies
    assert client.get("/api/live/monitors", headers={"Cookie": f"{auth.SESSION_COOKIE}={old_cookie}"}).status_code == 401
    assert_login_page(client.get("/"))


def test_expired_tampered_and_rotated_sessions(client, monkeypatch):
    assert sign_in(client).status_code == 200
    token = client.cookies.get(auth.SESSION_COOKIE)
    _, key_hash = auth._sessions[token]
    auth._sessions[token] = (time.time() - 1, key_hash)
    assert client.get("/api/live/monitors").status_code == 401
    assert sign_in(client).status_code == 200
    assert client.get("/api/live/monitors", headers={"Cookie": f"{auth.SESSION_COOKIE}=forged"}).status_code == 401
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "new-browser-login-password")
    assert client.get("/api/live/monitors").status_code == 401


def test_cookie_writes_and_login_reject_cross_site(client):
    assert client.post("/auth/login", json={"password": PASSWORD}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert sign_in(client).status_code == 200
    for headers in ({}, {"Origin": "https://evil.example"}, {**ORIGIN, "Sec-Fetch-Site": "cross-site"}):
        assert client.post("/api/live/add", json={}, headers=headers).status_code == 403
        assert client.post("/auth/logout", headers=headers).status_code == 403
    assert client.get("/api/live/monitors").status_code == 200


def test_login_rate_limit_and_recovery(client):
    for _ in range(5):
        assert sign_in(client, "wrong").status_code == 401
    response = sign_in(client)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0
    peer = next(iter(auth._login_attempts))
    auth._login_attempts[peer] = (time.time() - 1, 5)
    assert sign_in(client).status_code == 200


@pytest.mark.parametrize("payload", [[], {}, {"password": 123}, {"password": ""}, {"password": "\ud800"}])
def test_invalid_login_body(client, payload):
    import json
    response = client.post("/auth/login", content=json.dumps(payload), headers=ORIGIN)
    assert response.status_code == 400
    assert "set-cookie" not in response.headers


def test_oversized_body_and_unicode_password(client, monkeypatch):
    assert client.post("/auth/login", content=b"x" * 8193, headers=ORIGIN).status_code == 413
    password = "中文密码-足够长的访问密码-2026"
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", password)
    assert sign_in(client, password).status_code == 200
    assert client.get("/api/live/monitors").status_code == 200


def test_bearer_compatibility_and_local_bypass(client, monkeypatch):
    assert client.get("/api/live/monitors", headers={"Authorization": f"Bearer {PASSWORD}"}).status_code == 200
    monkeypatch.delenv("DOUYIN_GET_ACCESS_KEY")
    monkeypatch.delenv("DOUYIN_GET_FORCE_AUTH")
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    assert_console_page(client.get("/"))
    assert client.get("/auth/session").json() == {"required": False}


def test_public_https_origin_behind_http_proxy(client, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_PUBLIC_ORIGIN", "https://testserver")
    response = client.post("http://testserver/auth/login", json={"password": PASSWORD}, headers=ORIGIN)
    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]
    token = client.cookies.get(auth.SESSION_COOKIE)
    assert client.post("http://testserver/api/live/add", json={}, headers={**ORIGIN, "Cookie": f"{auth.SESSION_COOKIE}={token}"}).status_code == 422

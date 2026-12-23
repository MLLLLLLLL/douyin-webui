# coding: utf-8
from pathlib import Path

from cookie.get_douyin_cookie import capture_cookies, resolve_chrome_executable


def test_resolve_chrome_prefers_playwright_browsers_path(tmp_path, monkeypatch):
    chrome = tmp_path / "chromium-1234" / "chrome-win64" / "chrome.exe"
    chrome.parent.mkdir(parents=True)
    chrome.write_bytes(b"x")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr("cookie.get_douyin_cookie.shutil.which", lambda _name: None)
    monkeypatch.setattr("cookie.get_douyin_cookie._WINDOWS_CHROME_PATHS", [])
    assert Path(resolve_chrome_executable()) == chrome


def test_capture_cookies_requires_browser_in_chinese(monkeypatch):
    monkeypatch.setattr("cookie.get_douyin_cookie.browser_login_unavailable_reason", lambda: "")
    monkeypatch.setattr("cookie.get_douyin_cookie.resolve_chrome_executable", lambda: None)
    try:
        capture_cookies(write_env=False, auto_confirm=True)
    except RuntimeError as exc:
        assert str(exc) == "未找到可用浏览器。请重装桌面版，或安装 Google Chrome。"
    else:
        raise AssertionError("expected RuntimeError")

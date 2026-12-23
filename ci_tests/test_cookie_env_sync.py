# coding: utf-8
"""T7 回归：保存 Cookie 到 .env 后必须同步 os.environ，否则 load_dotenv(override=False) 一直返回旧值。"""

from __future__ import annotations

import os

from cookie.get_douyin_cookie import persist_cookie_env
from douyin_get.core.config import load_runtime_config


def test_persist_cookie_env_updates_file_and_process_env(tmp_path, monkeypatch):
    env_file = tmp_path / "datas" / "secrets" / ".env"
    monkeypatch.setenv("DY_COOKIES", "old=1")
    monkeypatch.setenv("DY_LIVE_COOKIES", "old_live=1")

    written = persist_cookie_env("sessionid=new; ttwid=abc", "live=new", env_path=env_file)

    assert written == env_file
    text = env_file.read_text(encoding="utf-8")
    assert "DY_COOKIES='sessionid=new; ttwid=abc'" in text
    assert "DY_LIVE_COOKIES='live=new'" in text
    assert os.environ["DY_COOKIES"] == "sessionid=new; ttwid=abc"
    assert os.environ["DY_LIVE_COOKIES"] == "live=new"


def test_runtime_config_sees_refreshed_cookie_without_restart(tmp_path, monkeypatch):
    env_file = tmp_path / "datas" / "secrets" / ".env"
    monkeypatch.setenv("DOUYIN_GET_ENV_PATH", str(env_file))
    monkeypatch.setenv("DY_COOKIES", "old=1")
    monkeypatch.setenv("DY_LIVE_COOKIES", "old_live=1")

    persist_cookie_env("fresh=1", "fresh_live=1", env_path=env_file)

    cfg = load_runtime_config(tmp_path)  # load_dotenv(override=False) 不会覆盖旧值，靠 os.environ 同步生效
    assert cfg.dy_cookies == "fresh=1"
    assert cfg.dy_live_cookies == "fresh_live=1"


def test_persist_cookie_env_upserts_existing_keys_in_place(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER='keep'\nDY_COOKIES='stale'\n", encoding="utf-8")

    persist_cookie_env("a=1", "b=2", env_path=env_file)

    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert lines == ["OTHER='keep'", "DY_COOKIES='a=1'", "DY_LIVE_COOKIES='b=2'"]

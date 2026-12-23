# coding: utf-8
from __future__ import annotations

from pathlib import Path


def test_static_dir_uses_bundle_root():
    from douyin_get.core.paths import get_bundle_root
    import web_server

    assert Path(web_server.static_dir).resolve() == (get_bundle_root() / "static").resolve()


def test_datas_file_count_uses_runtime_root(tmp_path, monkeypatch):
    from api import dashboard
    from douyin_get.core.paths import get_runtime_root

    datas = get_runtime_root() / "datas"
    datas.mkdir(parents=True, exist_ok=True)
    (datas / "desktop-count.txt").write_text("x", encoding="utf-8")
    dashboard._datas_file_count_cache["expires_at"] = 0.0
    assert dashboard._count_datas_files_cached() >= 1


def test_static_dir_follows_patched_bundle_root(tmp_path, monkeypatch):
    import douyin_get.core.paths as core_paths
    import web_server

    fake_bundle = tmp_path / "bundle"
    (fake_bundle / "static").mkdir(parents=True)
    monkeypatch.setattr(core_paths, "get_bundle_root", lambda: fake_bundle)
    monkeypatch.setattr(web_server, "static_dir", core_paths.get_bundle_root() / "static")
    assert web_server.static_dir == fake_bundle / "static"


from fastapi.testclient import TestClient


def test_set_download_dir_persists(tmp_path, monkeypatch):
    import web_server
    from utils import download_settings as ds

    # 与桌面壳 buildSidecarEnv 的显式本地目录策略保持一致。
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "0")
    target = tmp_path / "exports"
    target.mkdir()
    monkeypatch.setattr(ds, "_settings_path", lambda: tmp_path / "download_settings.json")
    monkeypatch.setattr(ds, "_default_download_dir", lambda: tmp_path / "Downloads")
    client = TestClient(web_server.app)
    response = client.post("/api/settings/download-dir", json={"download_dir": str(target)})
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["download_dir"] == str(target.resolve())

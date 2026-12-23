# coding: utf-8
"""T5 回归：DOUYIN_GET_RUNTIME_ROOT 覆盖运行时根目录；测试 session 不触碰真实 datas/。"""

from __future__ import annotations

from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_runtime_root_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    from douyin_get.core.paths import get_runtime_root

    assert get_runtime_root() == tmp_path.resolve()


def test_runtime_root_blank_env_falls_back_to_project(monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", "   ")
    from douyin_get.core.paths import find_project_root, get_runtime_root

    assert get_runtime_root() == find_project_root()


def test_bundle_root_is_not_redirected(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    from douyin_get.core.paths import find_project_root, get_bundle_root

    assert get_bundle_root() == find_project_root()


def test_api_profile_store_follows_runtime_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    from services.api_profiles.store import ApiProfileStore

    store = ApiProfileStore()
    assert store.config_path == tmp_path.resolve() / "datas" / "config" / "api_profiles.json"
    assert store.secrets_path == tmp_path.resolve() / "datas" / "secrets" / "api_profiles.json"


def test_session_runtime_root_is_a_temporary_directory():
    """conftest 必须在导入项目模块之前把运行时根指向临时目录。"""
    from utils.app_paths import get_runtime_root

    root = get_runtime_root()
    assert root.name.startswith("douyin-get-test-")
    assert root != _PROJECT_ROOT
    assert not str(root).startswith(str(_PROJECT_ROOT))


def test_api_profile_singleton_is_isolated_per_test(tmp_path):
    from services.api_profiles import get_api_profile_service

    service = get_api_profile_service()
    assert str(service.store.config_path).startswith(str(tmp_path))


def test_runtime_root_env_wins_when_frozen(tmp_path, monkeypatch):
    import sys
    from douyin_get.core import paths

    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "elsewhere" / "douyin_get_backend.exe"))
    assert paths.get_runtime_root() == tmp_path.resolve()


def test_runtime_root_frozen_without_env_uses_executable_dir(tmp_path, monkeypatch):
    import sys
    from douyin_get.core import paths

    monkeypatch.delenv("DOUYIN_GET_RUNTIME_ROOT", raising=False)
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", "")
    exe = tmp_path / "pack" / "douyin_get_backend.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert paths.get_runtime_root() == exe.resolve().parent


def test_download_settings_resolves_root_lazily(tmp_path, monkeypatch):
    """设置路径必须在调用时求值。

    模块级 ``_SETTINGS_PATH = get_runtime_root() / ...`` 会让
    ``DOUYIN_GET_RUNTIME_ROOT`` 的后续变更与 ``app_paths`` 上的替换同时失效：
    针对存储边界的用例会绕过真实校验路径，变成断言不到任何东西的空跑。
    """
    from utils import app_paths, download_settings

    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: tmp_path)
    assert download_settings._settings_path() == tmp_path / "datas" / "download_settings.json"
    assert download_settings._default_download_dir() == tmp_path / "datas" / "Downloads"

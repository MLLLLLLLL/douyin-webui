"""回归：已保存目录因文件系统变化失效时，仍能重新选择且不放宽导出。"""

import errno
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from utils import app_paths, download_settings, output_dir
from web_server import app


@pytest.fixture
def picker_runtime(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "1")
    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: runtime)
    return runtime


@pytest.fixture
def local_api_client(picker_runtime, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "0")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "")
    monkeypatch.setenv("DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(picker_runtime))
    monkeypatch.delenv("DOUYIN_GET_PUBLIC_ORIGIN", raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    yield client
    client.close()


@pytest.fixture
def native_picker(monkeypatch):
    # 只替换图形系统，目录校验、文件操作和配置持久化均使用真实实现。
    state = SimpleNamespace(chosen="", initial_dirs=[], destroyed=0)

    class Root:
        def withdraw(self):
            pass

        def attributes(self, *args):
            pass

        def destroy(self):
            state.destroyed += 1

    def askdirectory(*, title, initialdir, mustexist):
        state.initial_dirs.append(initialdir)
        return state.chosen

    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(
        Tk=Root, TclError=RuntimeError, filedialog=SimpleNamespace(askdirectory=askdirectory),
    ))
    return state


@pytest.fixture(params=["directory-became-file", "parent-became-file", "permission-denied"])
def unavailable_saved_directory(picker_runtime, monkeypatch, request):
    current = picker_runtime / "datas" / "old-parent" / "legacy"
    download_settings.set_download_dir(str(current))
    original = download_settings._settings_path().read_bytes()
    blocker = None
    if request.param == "permission-denied":
        real_makedirs = output_dir.os.makedirs

        def deny_current(path, *args, **kwargs):
            if Path(path) == current:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return real_makedirs(path, *args, **kwargs)

        monkeypatch.setattr(output_dir.os, "makedirs", deny_current)
    else:
        current.rmdir()
        blocker = current
        if request.param == "parent-became-file":
            current.parent.rmdir()
            blocker = current.parent
        blocker.write_text("existing data must remain unchanged", encoding="utf-8")
    return SimpleNamespace(runtime=picker_runtime, current=current, original=original, blocker=blocker)


def assert_blocker_preserved(state):
    if state.blocker is not None:
        assert state.blocker.read_text(encoding="utf-8") == "existing data must remain unchanged"


def test_picker_recovers_filesystem_error_only_after_explicit_reselection(
    unavailable_saved_directory, native_picker,
):
    state = unavailable_saved_directory
    chosen = state.runtime / "datas" / "recovered"
    chosen.mkdir()
    native_picker.chosen = str(chosen)
    with pytest.raises((OSError, HTTPException)):
        download_settings.write_export_file("result.txt", "must not write")

    result = download_settings.pick_download_dir()

    assert result == str(chosen)
    assert native_picker.initial_dirs == [str(state.runtime / "datas" / "Downloads")]
    assert native_picker.destroyed == 1
    assert download_settings._settings_path().read_bytes() == state.original
    assert not (state.runtime / "datas" / "Downloads" / "result.txt").exists()
    assert download_settings.set_download_dir(result) == str(chosen)
    exported = download_settings.write_export_file("result.txt", "recovered export")
    assert exported == chosen / "result.txt"
    assert exported.read_text(encoding="utf-8-sig") == "recovered export"
    assert_blocker_preserved(state)


def test_picker_cancel_filesystem_error_keeps_setting_and_strict_export(
    unavailable_saved_directory, native_picker,
):
    state = unavailable_saved_directory

    assert download_settings.pick_download_dir() is None

    assert download_settings.get_download_dir_for_display() == ""
    assert native_picker.initial_dirs == [str(state.runtime / "datas" / "Downloads")]
    assert native_picker.destroyed == 1
    assert download_settings._settings_path().read_bytes() == state.original
    with pytest.raises((OSError, HTTPException)):
        download_settings.write_export_file("result.txt", "must not write")
    assert not (state.runtime / "datas" / "Downloads" / "result.txt").exists()
    assert_blocker_preserved(state)


def test_picker_does_not_hide_unusable_default_directory(
    unavailable_saved_directory, native_picker,
):
    state = unavailable_saved_directory
    default = state.runtime / "datas" / "Downloads"
    default.write_text("default is also a file", encoding="utf-8")

    with pytest.raises(OSError):
        download_settings.pick_download_dir()

    assert native_picker.initial_dirs == []
    assert native_picker.destroyed == 1
    assert download_settings._settings_path().read_bytes() == state.original
    assert default.read_text(encoding="utf-8") == "default is also a file"
    assert_blocker_preserved(state)


def test_picker_cancel_rechecks_directory_that_becomes_unusable_while_open(
    picker_runtime, native_picker,
):
    current = picker_runtime / "datas" / "current"
    download_settings.set_download_dir(str(current))
    original = download_settings._settings_path().read_bytes()
    assert download_settings.pick_download_dir() is None
    current.rmdir()
    current.write_text("changed before cancellation response", encoding="utf-8")

    assert download_settings.get_download_dir_for_display() == ""

    assert native_picker.initial_dirs == [str(current)]
    assert download_settings._settings_path().read_bytes() == original
    assert current.read_text(encoding="utf-8") == "changed before cancellation response"
    assert not download_settings._default_download_dir().exists()


@pytest.mark.parametrize("endpoint", [
    "/api/settings/pick-download-dir", "/api/transcribe/workflows/pick-download-dir",
])
def test_picker_api_cancel_unusable_directory_preserves_config_and_export_restriction(
    local_api_client, unavailable_saved_directory, native_picker, endpoint,
):
    state = unavailable_saved_directory

    response = local_api_client.post(endpoint)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["cancelled"] is True
    assert data["download_dir"] == ""
    if "writable" in data:
        assert data["writable"] is False
    assert native_picker.initial_dirs == [str(state.runtime / "datas" / "Downloads")]
    assert native_picker.destroyed == 1
    assert download_settings._settings_path().read_bytes() == state.original
    exported = local_api_client.post(
        "/api/settings/save-export", json={"filename": "result.txt", "content": "must not write"},
    )
    assert exported.status_code == 422, exported.text
    assert not (state.runtime / "datas" / "Downloads" / "result.txt").exists()
    assert_blocker_preserved(state)


@pytest.mark.parametrize("endpoint,persists_setting", [
    ("/api/settings/pick-download-dir", True),
    ("/api/transcribe/workflows/pick-download-dir", False),
])
def test_picker_api_reselects_after_filesystem_error(
    local_api_client, unavailable_saved_directory, native_picker, endpoint, persists_setting,
):
    state = unavailable_saved_directory
    chosen = state.runtime / "datas" / "recovered"
    chosen.mkdir()
    native_picker.chosen = str(chosen)

    response = local_api_client.post(endpoint)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["cancelled"] is False
    assert data["download_dir"] == str(chosen)
    assert native_picker.initial_dirs == [str(state.runtime / "datas" / "Downloads")]
    assert native_picker.destroyed == 1
    exported = local_api_client.post(
        "/api/settings/save-export", json={"filename": "result.txt", "content": "recovered export"},
    )
    if persists_setting:
        assert download_settings.get_download_dir() == str(chosen)
        assert exported.status_code == 200, exported.text
        assert (chosen / "result.txt").read_text(encoding="utf-8-sig") == "recovered export"
    else:
        # 工作流只返回所选路径，不改动全局导出目录。
        assert data["writable"] is True
        assert download_settings._settings_path().read_bytes() == state.original
        assert exported.status_code == 422, exported.text
        assert not (chosen / "result.txt").exists()
    assert not (state.runtime / "datas" / "Downloads" / "result.txt").exists()
    assert_blocker_preserved(state)

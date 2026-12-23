"""回归：本机免登录的写请求边界，以及导出目录沙箱。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from cookie import get_douyin_cookie as cookies
from utils import app_paths, download_settings, output_dir
from web_server import app


@pytest.fixture
def local_client(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("DOUYIN_GET_HOST", "127.0.0.1")
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "0")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "")
    monkeypatch.setenv("DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "1")
    monkeypatch.delenv("DOUYIN_GET_PUBLIC_ORIGIN", raising=False)
    monkeypatch.setenv("DY_COOKIES", "sessionid=previous-main")
    monkeypatch.setenv("DY_LIVE_COOKIES", "sessionid=previous-live")
    monkeypatch.setattr(cookies, "ENV_PATH", runtime / "datas" / "secrets" / ".env")
    monkeypatch.setattr(cookies, "OUTPUT_DIR", runtime / "datas" / "cookie")
    monkeypatch.setattr(cookies, "restrict_private_path", lambda *args, **kwargs: None)
    monkeypatch.setenv("DOUYIN_GET_ENV_PATH", str(cookies.ENV_PATH))
    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: runtime)
    client = TestClient(app)
    yield client, runtime
    client.close()


@pytest.mark.parametrize("headers", [
    {"Origin": "https://untrusted.example"},
    {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
])
def test_local_plaintext_cookie_import_rejects_cross_origin_before_writing(local_client, headers):
    client, _ = local_client
    response = client.post("/api/cookie/import", content=json.dumps({"dy_cookies": "sessionid=replaced"}),
                           headers={"Content-Type": "text/plain", **headers})
    assert response.status_code == 403
    assert not cookies.ENV_PATH.exists()


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}])
def test_local_same_origin_and_headerless_cli_can_import(local_client, headers):
    client, _ = local_client
    response = client.post("/api/cookie/import", json={"dy_cookies": "sessionid=allowed"}, headers=headers)
    assert response.status_code == 200
    assert "sessionid=allowed" in cookies.ENV_PATH.read_text(encoding="utf-8")
    assert client.get("/auth/session").json() == {"required": False}


def test_local_upload_rejects_cross_origin_before_multipart_parsing(local_client, monkeypatch):
    client, _ = local_client
    monkeypatch.delenv("DOUYIN_GET_DISABLE_MEDIA_UPLOAD", raising=False)
    response = client.post("/api/transcribe/upload-draft", content=b"invalid multipart",
                           headers={"Origin": "https://untrusted.example", "Content-Type": "multipart/form-data"})
    assert response.status_code == 403
    assert response.headers["connection"] == "close"


def test_explicit_bearer_write_remains_compatible(local_client, monkeypatch):
    client, _ = local_client
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "test-review-access-key")
    response = client.post("/api/cookie/import", json={"dy_cookies": "sessionid=bearer"},
                           headers={"Authorization": "Bearer test-review-access-key", "Origin": "https://api-client.example"})
    assert response.status_code == 200
    assert "sessionid=bearer" in cookies.ENV_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize("port,origin_source", [
    (8041, "none"), (8041, "parent"), (49173, "dotenv"), (49173, "both"),
])
def test_desktop_writes_use_actual_loopback_origin_after_config_load(
    local_client, monkeypatch, port, origin_source,
):
    from douyin_get.core.config import load_runtime_config

    _, runtime = local_client
    node = shutil.which("node")
    assert node, "Desktop integration tests require Node.js, as configured in CI"
    cloud_origin = "https://cloud.example.invalid"
    parent_env = {"DOUYIN_GET_PUBLIC_ORIGIN": cloud_origin} if origin_source in {"parent", "both"} else {}
    # The Electron shell owns the builder; ci_tests keeps a copy so this repo can run alone.
    result = subprocess.run(
        [node, "--input-type=module", "-e", """
import { readFileSync } from 'node:fs';
import { buildSidecarEnv } from './ci_tests/desktop-sidecar-env.mjs';
console.log(JSON.stringify(buildSidecarEnv(JSON.parse(readFileSync(0, 'utf8')))));
"""],
        input=json.dumps({"port": port, "runtimeRoot": str(runtime),
                          "pathEnv": os.environ.get("PATH", ""), "parentEnv": parent_env}),
        cwd=Path(__file__).resolve().parents[1], capture_output=True, encoding="utf-8", check=True,
        timeout=10,
    )
    for name, value in json.loads(result.stdout).items():
        monkeypatch.setenv(name, value)
    if origin_source in {"dotenv", "both"}:
        cookies.ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        cookies.ENV_PATH.write_text(f"DOUYIN_GET_PUBLIC_ORIGIN={cloud_origin}\n", encoding="utf-8")
    load_runtime_config(runtime)

    origin = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("DOUYIN_GET_ALLOWED_HOSTS", "127.0.0.1")
    # Desktop login requires a graphical session; do not launch a real browser in CI.
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(cookies, "resolve_chrome_executable", lambda: None)
    with TestClient(app, base_url=origin) as desktop_client:
        target = runtime / "datas" / "chosen"
        response = desktop_client.post(
            "/api/settings/download-dir", json={"download_dir": str(target)},
            headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["download_dir"] == str(target.resolve())
        saved = download_settings._settings_path().read_bytes()
        for foreign_origin in (cloud_origin, "http://127.0.0.1:8040"):
            response = desktop_client.post(
                "/api/settings/download-dir", json={"download_dir": str(runtime / "rejected")},
                headers={"Origin": foreign_origin, "Sec-Fetch-Site": "same-origin"},
            )
            assert response.status_code == 403
        assert download_settings._settings_path().read_bytes() == saved
        assert not (runtime / "rejected").exists()
        info = desktop_client.get("/api/cookie/list").json()["data"]
        assert info["browser_login_available"] is True
        for endpoint in ("/api/cookie/login", "/api/cookie/refresh"):
            response = desktop_client.post(endpoint, headers={"Origin": origin})
            assert response.status_code == 409
            # Real capture must reach browser discovery, rather than reject the desktop as online.
            assert "未找到可用浏览器" in response.json()["detail"]


def test_authenticated_export_cannot_select_directory_outside_sandbox(local_client, tmp_path, monkeypatch):
    client, _ = local_client
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "test-review-access-key")
    outside = tmp_path / "outside"
    response = client.post("/api/settings/download-dir", json={"download_dir": str(outside)},
                           headers={"Authorization": "Bearer test-review-access-key"})
    assert response.status_code == 422
    assert not outside.exists()
    assert not download_settings._settings_path().exists()


def test_export_rechecks_previously_saved_directory_after_sandbox_enabled(local_client, tmp_path):
    client, _ = local_client
    outside = tmp_path / "outside"
    outside.mkdir()
    original = outside / "keep.txt"
    original.write_text("do not replace", encoding="utf-8")
    settings = download_settings._settings_path()
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"download_dir": str(outside)}), encoding="utf-8")
    response = client.post("/api/settings/save-export", json={"filename": "keep.txt", "content": "changed"})
    assert response.status_code == 422
    assert original.read_text(encoding="utf-8") == "do not replace"


@pytest.mark.parametrize("sandbox", ["1", "0"])
@pytest.mark.parametrize("raw", [r"\\untrusted.invalid\share", r"\/untrusted.invalid/share", r"/\untrusted.invalid/share"])
def test_download_directory_always_rejects_unc(local_client, monkeypatch, sandbox, raw):
    client, _ = local_client
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", sandbox)
    # 网络边界必须拦截在解析/创建前，测试本身不能访问网络共享。
    real_makedirs = download_settings.os.makedirs
    real_resolve = Path.resolve

    def reject_network_resolve(path, *args, **kwargs):
        if str(path).replace("\\", "/").startswith("//"):
            pytest.fail("UNC path reached filesystem resolution")
        return real_resolve(path, *args, **kwargs)

    def reject_network(path, *args, **kwargs):
        if str(path).replace("\\", "/").startswith("//"):
            pytest.fail("UNC path reached filesystem access")
        return real_makedirs(path, *args, **kwargs)

    monkeypatch.setattr(download_settings.os, "makedirs", reject_network)
    monkeypatch.setattr(Path, "resolve", reject_network_resolve)
    response = client.post("/api/settings/download-dir", json={"download_dir": raw})
    assert response.status_code == 422
    assert not download_settings._settings_path().exists()


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize("raw", [
    r"\/untrusted.invalid/share", r"/\untrusted.invalid/share",
    r"  \/untrusted.invalid/share  ", r"/\?\UNC\untrusted.invalid\share",
])
def test_network_path_variants_rejected_before_filesystem_access(monkeypatch, tmp_path, sandbox, raw):
    def forbid_filesystem(*args, **kwargs):
        pytest.fail("Network path must be rejected before filesystem access")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "resolve", forbid_filesystem)
        guard.setattr(output_dir.os, "makedirs", forbid_filesystem)
        with pytest.raises(HTTPException) as error:
            output_dir.resolve_output_dir(raw, allowed_root=tmp_path, sandbox=sandbox)
    assert error.value.status_code == 422
    assert "UNC" in error.value.detail


@pytest.mark.parametrize("custom", [False, True])
def test_sandbox_export_writes_under_datas(local_client, custom):
    client, runtime = local_client
    expected = runtime / "datas" / ("reports" if custom else "Downloads")
    if custom:
        response = client.post("/api/settings/download-dir", json={"download_dir": str(expected)})
        assert response.status_code == 200
    response = client.post("/api/settings/save-export", json={"filename": "result.txt", "content": "测试结果"})
    assert response.status_code == 200
    saved = Path(response.json()["data"]["saved_path"])
    assert saved == expected / "result.txt"
    assert saved.read_text(encoding="utf-8-sig") == "测试结果"


def test_desktop_explicitly_disabled_sandbox_can_export_elsewhere(local_client, tmp_path, monkeypatch):
    client, _ = local_client
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "0")
    target = tmp_path / "desktop-exports"
    assert client.post("/api/settings/download-dir", json={"download_dir": str(target)}).status_code == 200
    response = client.post("/api/settings/save-export", json={"filename": "result.txt", "content": "desktop"})
    assert response.status_code == 200
    assert (target / "result.txt").read_text(encoding="utf-8-sig") == "desktop"


@pytest.fixture
def native_picker(monkeypatch):
    # Only replace the OS dialog; path validation, routes and persistence stay real.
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


@pytest.fixture(params=["outside", "unc"])
def invalid_saved_directory(local_client, tmp_path, request):
    client, runtime = local_client
    raw = str(tmp_path / "legacy-outside") if request.param == "outside" else r"\/untrusted.invalid/share"
    settings = download_settings._settings_path()
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"download_dir": raw}), encoding="utf-8")
    return client, runtime, settings.read_bytes()


def test_picker_recovers_invalid_saved_directory(invalid_saved_directory, native_picker):
    client, runtime, _ = invalid_saved_directory
    native_picker.chosen = str(runtime / "datas" / "recovered")
    payload = {"filename": "result.txt", "content": "recovered export"}
    assert client.post("/api/settings/save-export", json=payload).status_code == 422

    response = client.post("/api/settings/pick-download-dir")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"cancelled": False, "download_dir": native_picker.chosen}
    assert native_picker.initial_dirs == [str(runtime / "datas" / "Downloads")]
    assert native_picker.destroyed == 1
    assert json.loads(download_settings._settings_path().read_text(encoding="utf-8"))["download_dir"] == native_picker.chosen
    assert client.post("/api/settings/save-export", json=payload).status_code == 200
    assert (Path(native_picker.chosen) / "result.txt").read_text(encoding="utf-8-sig") == "recovered export"


@pytest.mark.parametrize("endpoint", ["/api/settings/pick-download-dir", "/api/transcribe/workflows/pick-download-dir"])
def test_picker_cancel_invalid_directory_keeps_config_and_export_restriction(
    invalid_saved_directory, native_picker, endpoint,
):
    client, runtime, original = invalid_saved_directory
    response = client.post(endpoint)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["cancelled"] is True
    # An unselected fallback must not replace the UI's saved-directory label.
    assert data["download_dir"] == ""
    if "writable" in data:
        assert data["writable"] is False
    assert native_picker.initial_dirs == [str(runtime / "datas" / "Downloads")]
    assert native_picker.destroyed == 1
    assert download_settings._settings_path().read_bytes() == original
    response = client.post("/api/settings/save-export", json={"filename": "result.txt", "content": "blocked"})
    assert response.status_code == 422
    assert not (runtime / "datas" / "Downloads" / "result.txt").exists()


@pytest.mark.parametrize("endpoint", ["/api/settings/pick-download-dir", "/api/transcribe/workflows/pick-download-dir"])
def test_picker_fallback_does_not_allow_new_outside_selection(local_client, tmp_path, native_picker, endpoint):
    client, runtime = local_client
    settings = download_settings._settings_path()
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"download_dir": str(tmp_path / "old-outside")}), encoding="utf-8")
    original = settings.read_bytes()
    native_picker.chosen = str(tmp_path / "new-outside")
    response = client.post(endpoint)
    assert response.status_code == 422, response.text
    assert native_picker.initial_dirs == [str(runtime / "datas" / "Downloads")]
    assert settings.read_bytes() == original
    assert not Path(native_picker.chosen).exists()


@pytest.mark.parametrize("sandbox", ["1", "0"])
def test_picker_keeps_valid_current_directory(local_client, tmp_path, monkeypatch, native_picker, sandbox):
    client, runtime = local_client
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", sandbox)
    current = runtime / "datas" / "custom" if sandbox == "1" else tmp_path / "desktop-custom"
    assert client.post("/api/settings/download-dir", json={"download_dir": str(current)}).status_code == 200
    original = download_settings._settings_path().read_bytes()
    response = client.post("/api/settings/pick-download-dir")
    assert response.status_code == 200
    assert response.json()["data"]["download_dir"] == str(current)
    assert response.json()["data"]["cancelled"] is True
    assert native_picker.initial_dirs == [str(current)]
    assert download_settings._settings_path().read_bytes() == original


def test_picker_fallback_still_validates_default_directory(local_client, tmp_path, monkeypatch, native_picker):
    client, _ = local_client
    unsafe_default = tmp_path / "unsafe-default"
    monkeypatch.setattr(download_settings, "_default_download_dir", lambda: unsafe_default)
    response = client.post("/api/settings/pick-download-dir")
    assert response.status_code == 409
    assert native_picker.initial_dirs == []
    assert not unsafe_default.exists()

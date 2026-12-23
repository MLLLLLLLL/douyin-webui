"""Check the deployment probe against the application's actual API contract."""

from contextlib import nullcontext
from pathlib import Path
import runpy
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest


check_server = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/server-smoke.py"))["check_server"]


@pytest.mark.parametrize("upload_disabled", [True, False])
def test_cloud_deployment_probe_checks_real_routes(monkeypatch, upload_disabled):
    import web_server

    token = "server-smoke-regression-access-key"
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", token)
    monkeypatch.setenv("DOUYIN_GET_DISABLE_MEDIA_UPLOAD", "1" if upload_disabled else "0")
    client = TestClient(web_server.app)

    class Opener:
        def open(self, request, timeout):
            response = client.request(request.get_method(), request.full_url,
                                      content=request.data, headers=request.headers,
                                      follow_redirects=False)
            return nullcontext(SimpleNamespace(status=response.status_code, read=lambda: response.content))

    monkeypatch.setitem(check_server.__globals__, "build_opener", lambda *handlers: Opener())
    try:
        if upload_disabled:
            check_server("http://127.0.0.1:8000", token)
        else:
            with pytest.raises(ValueError, match="实际 HTTP 422"):
                check_server("http://127.0.0.1:8000", token)
    finally:
        client.close()

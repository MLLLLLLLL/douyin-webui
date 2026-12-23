"""作品详情请求必须携带 Argus 网关所需的请求头。"""
import asyncio

import httpx

from services.collect.api import DouyinAPI


def test_work_detail_passes_argus_gateway_without_replacing_cookie(monkeypatch):
    cookie = "UIFID_TEMP=fixture-uifid; sessionid=fixture-session"
    monkeypatch.setattr(DouyinAPI, "_load_sign_js", lambda self: None)

    def gateway(request):
        assert request.url.path == "/aweme/v1/web/aweme/detail/"
        assert request.headers["cookie"] == cookie
        if not request.headers.get("x-tt-argus"):
            return httpx.Response(
                403, text="Blocked by ArgusSecurityPlugin Signature Not Found"
            )
        return httpx.Response(
            200, json={"status_code": 0, "aweme_detail": {"aweme_id": "123"}}
        )

    async def collect():
        async with DouyinAPI(cookie) as api:
            api._request_client._client = httpx.AsyncClient(
                transport=httpx.MockTransport(gateway), trust_env=False
            )
            return await api.fetch_work_detail("123")

    assert asyncio.run(collect()) == {
        "status_code": 0, "aweme_detail": {"aweme_id": "123"}
    }

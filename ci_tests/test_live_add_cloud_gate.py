# coding: utf-8
"""/api/live/add 云端转写门禁：只放行 DashScope qwen 音频与 MiMo 预设，错误可读且不触达 add_monitor。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import live as live_api
from services.api_profiles.models import ApiModel, ApiProfile, ProfileValidationError

QWEN_MODEL = "qwen-audio-3.0-asr-flash"


class _FakeService:
    def __init__(self, profile=None, error=None):
        self._profile = profile
        self._error = error

    def resolve(self, capability, profile_id="", model_id=""):
        assert capability == "live_transcribe_cloud"
        if self._error is not None:
            raise self._error
        return self._profile, self._profile.models[0]


def _manual_chat_profile() -> ApiProfile:
    return ApiProfile(
        profile_id="manual", name="手动", provider="openai_compatible", protocol="chat_completions",
        base_url="https://example.com/v1", models=[ApiModel("m1", "", "custom", True, [])],
        default_model_id="m1", capabilities=["live_transcribe_cloud"],
    )


def _body(**overrides):
    body = {
        "room_url": "https://live.douyin.com/123456",
        "enable_transcribe": True,
        "asr_engine": "cloud",
        "api_profile_id": "manual",
    }
    body.update(overrides)
    return body


@pytest.fixture
def client(monkeypatch):
    import web_server
    import dy_live.server as live_server

    def _must_not_reach(*_args, **_kwargs):
        raise AssertionError("协议门禁应在 add_monitor 之前拦截")

    monkeypatch.setattr(live_server, "add_monitor", _must_not_reach)
    c = TestClient(web_server.app)
    yield c, web_server


def test_manual_chat_completions_profile_is_rejected_422(client, monkeypatch):
    c, web_server = client
    monkeypatch.setattr(live_api, "api_profile_service", lambda: _FakeService(_manual_chat_profile()))
    resp = c.post("/api/live/add", json=_body())
    assert resp.status_code == 422
    assert "不支持直播转写协议" in resp.json()["detail"]


def test_missing_live_profile_is_reported_as_422_not_500(client, monkeypatch):
    c, web_server = client
    err = ProfileValidationError("未配置能力为 live_transcribe_cloud 的 API")
    monkeypatch.setattr(live_api, "api_profile_service", lambda: _FakeService(error=err))
    resp = c.post("/api/live/add", json=_body(api_profile_id=None))
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "invalid_api_profile"
    assert "live_transcribe_cloud" in detail["message"]


def test_qwen_profile_passes_gate(client, monkeypatch):
    """qwen_audio_sse 通过门禁后才会走到 normalize_live_input/add_monitor（此处用桩截停）。"""
    c, web_server = client
    qwen = ApiProfile(
        profile_id="qwen-1", name="DashScope", provider="dashscope", protocol="qwen_audio_sse",
        base_url="https://dashscope.aliyuncs.com",
        models=[ApiModel(QWEN_MODEL, "", "custom", True, [])], default_model_id=QWEN_MODEL,
        capabilities=["live_transcribe_cloud"],
    )
    monkeypatch.setattr(live_api, "api_profile_service", lambda: _FakeService(qwen))
    import dy_live.server as live_server

    reached = {}

    def fake_normalize(url):
        reached["url"] = url
        raise ValueError("门禁已通过，测试到此为止")

    monkeypatch.setattr(live_server, "normalize_live_input", fake_normalize)
    resp = c.post("/api/live/add", json=_body(api_profile_id="qwen-1"))
    assert reached["url"] == "https://live.douyin.com/123456"
    assert resp.status_code != 422 or "不支持直播转写协议" not in str(resp.json())

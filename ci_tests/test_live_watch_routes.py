"""守候 API 的认证、共享配置门禁、停止映射与写入失败保护。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import web_server
from services.api_profiles.models import ApiModel, ApiProfile, ProfileValidationError
from utils.auth import require_auth


class Profiles:
    def resolve(self, capability, profile_id="", model_id=""):
        assert capability == "live_transcribe_cloud"
        if profile_id == "deleted":
            raise ProfileValidationError("转写配置已删除")
        model = ApiModel("qwen-audio-3.0-asr-flash", "", "custom", True, [])
        return ApiProfile(profile_id="pinned", name="测试", provider="dashscope",
                          protocol="qwen_audio_sse", base_url="https://dashscope.aliyuncs.com",
                          models=[model], default_model_id=model.model_id,
                          capabilities=[capability]), model


class Manager:
    def __init__(self):
        self.items = []
        self.error = None
        self.paused = None

    def create(self, config):
        if self.error:
            raise self.error
        item = {"id": "w1", "config": config, "enabled": True, "status": "waiting"}
        self.items.append(item)
        return item

    def list(self):
        return self.items

    def health(self):
        return {"last_error": ""}

    def resume(self, watch_id):
        pytest.fail("已删除的云转写配置不应恢复守候")

    def pause_monitor(self, monitor_id):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        self.paused = monitor_id
        return True


@pytest.fixture
def configured(monkeypatch, tmp_path):
    from api import live as live_api

    manager = Manager()
    monkeypatch.setattr(live_api, "_live_watch_manager", manager)
    monkeypatch.setattr(live_api, "api_profile_service", lambda: Profiles())
    monkeypatch.setattr(live_api, "resolve_output_dir", lambda *_args: str(tmp_path))

    async def allow():
        return True

    web_server.app.dependency_overrides[require_auth] = allow
    try:
        yield TestClient(web_server.app), manager
    finally:
        web_server.app.dependency_overrides.pop(require_auth, None)


def test_create_pins_cloud_route_without_credentials(configured):
    client, manager = configured
    response = client.post("/api/live/watches", json={"room_url": "123456"})
    assert response.status_code == 200
    config = manager.items[0]["config"]
    assert config["room_url"] == "https://live.douyin.com/123456"
    assert config["interval_seconds"] == 60
    assert config["enable_chat"] and config["enable_transcribe"]
    assert config["asr_engine"] == "cloud" and not config["enable_record"]
    assert (config["api_profile_id"], config["api_model_id"]) == ("pinned", "qwen-audio-3.0-asr-flash")
    assert not any("credential" in key or "cookie" in key for key in config)


@pytest.mark.parametrize("override", [{"enable_chat": False}, {"enable_transcribe": False},
                                     {"enable_record": True}, {"asr_engine": "whisper"},
                                     {"interval_seconds": 1}])
def test_rejects_options_that_break_watch_contract(configured, override):
    client, manager = configured
    response = client.post("/api/live/watches", json={"room_url": "123456", **override})
    assert response.status_code == 422
    assert not manager.items


def test_failed_persistence_is_not_reported_as_success(configured):
    client, manager = configured
    manager.error = OSError("sensitive-store-path")
    response = client.post("/api/live/watches", json={"room_url": "123456"})
    assert response.status_code == 500
    assert "sensitive-store-path" not in response.text
    assert not manager.items


def test_resume_revalidates_deleted_profile(configured):
    client, manager = configured
    manager.items.append({"id": "w1", "config": {"room_url": "123456", "enable_chat": True,
        "enable_transcribe": True, "asr_engine": "cloud", "api_profile_id": "deleted"}})
    response = client.post("/api/live/watches/w1/resume")
    assert response.status_code == 422
    assert "转写配置已删除" in response.text


def test_stopping_automatic_session_pauses_watch_off_event_loop(configured, monkeypatch):
    client, manager = configured
    import dy_live.server as server
    monkeypatch.setattr(server, "remove_monitor", lambda *_args: pytest.fail("守候需先持久化暂停意图"))
    response = client.delete("/api/live/remove/session1")
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "paused"
    assert manager.paused == "session1"


def test_finalizing_automatic_transcript_also_pauses_watch(configured, monkeypatch):
    client, manager = configured
    import dy_live.server as server
    monkeypatch.setattr(server, "trigger_final_transcribe", lambda *_args: pytest.fail("自动场次需先暂停守候"))
    response = client.post("/api/live/transcript/session1/finalize")
    assert response.status_code == 200
    assert response.json()["data"] == {"monitor_id": "session1", "status": "finalizing"}
    assert manager.paused == "session1"


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/live/watches", None),
    ("POST", "/api/live/watches", {"room_url": "123456"}),
    ("POST", "/api/live/watches/w1/pause", None),
    ("POST", "/api/live/watches/w1/resume", None),
    ("DELETE", "/api/live/watches/w1", None),
])
def test_watch_operations_require_auth(monkeypatch, method, path, body):
    from api import live as live_api

    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "isolated-watch-test-key-32-characters")
    monkeypatch.setattr(live_api, "ensure_watch_manager",
                        lambda: pytest.fail("未认证请求不应到达守候服务"))
    client = TestClient(web_server.app)
    response = client.request(method, path, json=body)
    assert response.status_code == 401


@pytest.mark.parametrize("info,state", [
    ({"room_status": 2, "room_id": "100"}, "live"),
    ({"room_status": "4", "room_id": "100"}, "offline"),
    ({"room_status": 2}, "unknown"), ({"room_status": 4}, "unknown"),
    ({"room_status": 1, "room_id": "100"}, "unknown"),
    ({"room_status": 99, "room_id": "100"}, "unknown"),
    ({}, "unknown"), (None, "unknown"),
])
def test_probe_uses_only_explicit_identified_room_states(monkeypatch, info, state):
    import services.collect.api as api_module
    import douyin_get.core.config as config_module
    monkeypatch.setattr(config_module, "load_runtime_config", lambda: SimpleNamespace(dy_live_cookies="test-cookie"))

    class API:
        last_error = ""
        def __init__(self, cookie):
            assert cookie == "test-cookie"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            pass
        async def fetch_live_info(self, room):
            assert room == "123456"
            return info

    monkeypatch.setattr(api_module, "DouyinAPI", API)
    from api import live as live_api

    result = live_api._probe_live_room("https://live.douyin.com/123456")
    assert result["state"] == state
    assert bool(result["error"]) == (state == "unknown")

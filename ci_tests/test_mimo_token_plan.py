"""MiMo 计费切换：旧凭证保留、接口保存、文件及直播真实请求组装。"""

import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from api import settings as settings_api
from services.api_profiles.models import ProfileValidationError
from services.api_profiles.presets import MIMO_ASR_CONNECTIONS
from services.api_profiles.service import ApiProfileService
from services.api_profiles.store import ApiProfileStore
from services.asr.base import ChunkInfo
from services.asr.cloud_asr import CloudASREngine
from services.asr.config import ASRConfig
from services.asr.pcm_chunk import BYTES_PER_SECOND, build_wav
from services.transcribe.engine_factory import resolve_engine
from services.transcribe.models import CloudProviderError


@pytest.fixture
def service(tmp_path, monkeypatch):
    import services.api_profiles as pkg

    instance = ApiProfileService(ApiProfileStore(tmp_path))
    instance.store.set_migration_version(99)
    monkeypatch.setattr(pkg, "get_api_profile_service", lambda: instance)
    return instance


def test_switch_preserves_legacy_key_and_survives_restart(service):
    result = service.create_from_preset("mimo_asr", "payg-original")
    pid = result["profile_id"]
    # 模拟升级前仅保存一个 api_key 的配置。
    service.store.upsert(service.get(pid), {"api_key": "payg-original"})
    defaults = service.store.defaults()
    changed = service.create_from_preset("mimo_asr", "tp-cn-secret", "token_plan_cn")
    assert changed["profile_id"] == pid and not changed["created"]
    assert service.store.defaults() == defaults

    restarted = ApiProfileService(service.store)
    row = next(item for item in restarted.list_presets() if item["preset_id"] == "mimo_asr")
    assert row["connection_id"] == "token_plan_cn"
    assert row["base_url"] == MIMO_ASR_CONNECTIONS["token_plan_cn"]["base_url"]
    assert [x["key_configured"] for x in row["connection_options"]] == [True, True, False, False]
    public_data = json.dumps([restarted.list_profiles(), restarted.list_presets()])
    assert "payg-original" not in public_data and "tp-cn-secret" not in public_data
    assert "tp-cn-secret" not in service.store.config_path.read_text(encoding="utf-8")

    restarted.create_from_preset("mimo_asr", connection_id="pay_as_you_go")
    assert restarted.credentials(pid)["api_key"] == "payg-original"
    restarted.create_from_preset("mimo_asr", connection_id="token_plan_cn")
    assert restarted.credentials(pid)["api_key"] == "tp-cn-secret"
    assert len(restarted.list_profiles()) == 1


def test_generic_rekey_and_capability_upgrade_keep_plan(service):
    pid = service.create_from_preset("mimo_asr", "payg-original")["profile_id"]
    service.create_from_preset("mimo_asr", "ttp-cn-old", "token_plan_cn")
    profile = service.get(pid)
    profile.capabilities = ["transcribe_cloud"]
    profile.models[0].capabilities = ["transcribe_cloud"]
    service.store.upsert(profile, service.credentials(pid))
    service.model_options("live_transcribe_cloud")  # 触发旧预设能力补齐。
    assert service.get(pid).base_url == MIMO_ASR_CONNECTIONS["token_plan_cn"]["base_url"]
    service.update(pid, {"base_url": "https://example.com/v1"}, {"api_key": "ttp-cn-new"})
    service.create_from_preset("mimo_asr", "ttp-cn-rekey")  # 旧客户端省略计费方式。
    service.create_from_preset("mimo_asr", connection_id="pay_as_you_go")
    assert service.credentials(pid)["api_key"] == "payg-original"
    service.create_from_preset("mimo_asr", connection_id="token_plan_cn")
    assert service.credentials(pid)["api_key"] == "ttp-cn-rekey"
    assert "Token Plan" in service.model_options("live_transcribe_cloud")[0]["label"]


def test_regions_keep_separate_keys_and_do_not_reuse_another_region(service):
    pid = service.create_from_preset("mimo_asr", "tp-cn", "token_plan_cn")["profile_id"]
    with pytest.raises(ProfileValidationError, match="尚未保存"):
        service.create_from_preset("mimo_asr", connection_id="token_plan_sgp")
    assert service.credentials(pid)["api_key"] == "tp-cn"
    service.create_from_preset("mimo_asr", "tp-sgp", "token_plan_sgp")
    service.create_from_preset("mimo_asr", connection_id="token_plan_cn")
    assert service.credentials(pid)["api_key"] == "tp-cn"
    service.create_from_preset("mimo_asr", connection_id="token_plan_sgp")
    assert service.credentials(pid)["api_key"] == "tp-sgp"


@pytest.mark.parametrize("connection_id,key", [
    ("token_plan_cn", ""), ("token_plan_sgp", ""),
    ("token_plan_cn", "payg-wrong"), ("pay_as_you_go", "tp-wrong"),
    ("https://example.com/v1", "tp-wrong"),
])
def test_invalid_switch_does_not_change_saved_config(service, connection_id, key):
    service.create_from_preset("mimo_asr", "payg-original")
    before = service.store.read()
    with pytest.raises(ProfileValidationError):
        service.create_from_preset("mimo_asr", key, connection_id)
    assert service.store.read() == before


@pytest.mark.parametrize("connection_id", list(MIMO_ASR_CONNECTIONS))
def test_http_save_routes_file_and_live_audio_to_selected_endpoint(service, tmp_path, monkeypatch, connection_id):
    import web_server

    monkeypatch.setattr(settings_api, "api_profile_service", lambda: service)
    key = "payg-sample" if connection_id == "pay_as_you_go" else "tp-sample-" + connection_id
    with TestClient(web_server.app) as client:
        response = client.post("/api/settings/api-profiles/presets/mimo_asr", json={
            "api_key": key, "connection_id": connection_id,
        })
        assert response.status_code == 200, response.text
        pid = response.json()["data"]["profile_id"]
        # 无 Key 的切换请求可以重用当前方式的已保存凭证。
        assert client.post("/api/settings/api-profiles/presets/mimo_asr", json={
            "connection_id": connection_id,
        }).status_code == 200

    wav = tmp_path / "sample.wav"
    wav.write_bytes(build_wav(b"\x01\x00" * (BYTES_PER_SECOND // 2)))
    response = Mock(status_code=200)
    response.json.return_value = {"choices": [{"message": {"content": "你好。"}}]}
    post = Mock(return_value=response)
    monkeypatch.setattr("requests.post", post)
    _, file_engine = resolve_engine("mimo_asr", api_profile_id=pid)
    assert list(file_engine.transcribe_file(str(wav)))[0].text == "你好。"
    live = CloudASREngine(ASRConfig(api_profile_id=pid))
    chunk = ChunkInfo(index=0, path=str(wav), wall_clock_start=0, stream_elapsed_start=0, duration=1)
    assert live.transcribe_chunk(chunk)[0].text == "你好。"
    assert post.call_count == 2
    for call in post.call_args_list:
        assert call.args[0] == MIMO_ASR_CONNECTIONS[connection_id]["base_url"] + "/chat/completions"
        assert call.kwargs["headers"]["Authorization"] == "Bearer " + key
        payload = call.kwargs["json"]
        assert payload["model"] == "mimo-v2.5-asr"
        assert payload["messages"][0]["content"][0]["input_audio"]["data"].startswith("data:audio/wav;base64,")


@pytest.mark.parametrize("live_mode", [False, True])
def test_exhausted_plan_does_not_retry_or_fall_back(service, tmp_path, monkeypatch, live_mode):
    pid = service.create_from_preset("mimo_asr", "payg-saved")["profile_id"]
    service.create_from_preset("mimo_asr", "tp-empty-plan", "token_plan_cn")
    response = Mock(status_code=429)
    response.json.return_value = {"error": {"code": "insufficient_quota", "message": "额度耗尽"}}
    post = Mock(return_value=response)
    monkeypatch.setattr("requests.post", post)
    wav = tmp_path / "sample.wav"
    wav.write_bytes(build_wav(b"\x01\x00" * (BYTES_PER_SECOND // 2)))
    with pytest.raises(CloudProviderError) as caught:
        if live_mode:
            engine = CloudASREngine(ASRConfig(api_profile_id=pid))
            engine.transcribe_chunk(ChunkInfo(index=0, path=str(wav), wall_clock_start=0, stream_elapsed_start=0, duration=1))
        else:
            _, engine = resolve_engine("mimo_asr", api_profile_id=pid)
            list(engine.transcribe_file(str(wav)))
    assert caught.value.code == "quota_exhausted"
    assert post.call_count == 1
    assert "token-plan-cn" in post.call_args.args[0]
    assert service.credentials(pid)["api_key"] == "tp-empty-plan"


def test_http_rejects_invalid_plan_without_installing(service, monkeypatch):
    import web_server

    monkeypatch.setattr(settings_api, "api_profile_service", lambda: service)
    with TestClient(web_server.app) as client:
        response = client.post("/api/settings/api-profiles/presets/mimo_asr", json={
            "connection_id": "token_plan_cn", "api_key": "ordinary-key",
        })
        assert response.status_code == 422
        assert "不匹配" in response.text
    assert service.list_profiles() == []

# coding: utf-8
"""讯飞退场：数据契约拒绝 iflytek，迁移 v2 清理存量讯飞配置，环境变量不再导入讯飞。"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from services.api_profiles.models import ApiProfile, ProfileValidationError
from services.api_profiles.service import ApiProfileService
from services.api_profiles.store import ApiProfileStore

IFLYTEK_ID = "11111111-1111-1111-1111-111111111111"
LLM_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def isolated_env(monkeypatch):
    for name in (
        "DOUYIN_LLM_BASE_URL", "DOUYIN_LLM_API_KEY", "DOUYIN_LLM_MODEL", "ASR_QWEN_API_KEY",
        "ASR_IFLYTEK_APP_ID", "ASR_IFLYTEK_API_KEY", "ASR_IFLYTEK_API_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    with mock.patch("services.asr.qwen_api_key.get_qwen_api_key", return_value=""):
        yield


def _write_legacy_store(root, migration_version: int = 1):
    """写入一份 v1 时代的配置：一条讯飞 + 一条 LLM，直播云转写默认指向讯飞。"""
    config = root / "datas" / "config"
    secrets = root / "datas" / "secrets"
    config.mkdir(parents=True)
    secrets.mkdir(parents=True)
    (config / "api_profiles.json").write_text(json.dumps({
        "schema_version": 1,
        "migration_version": migration_version,
        "defaults": {
            "live_transcribe_cloud": IFLYTEK_ID,
            "live_insight": f"{LLM_ID}:deepseek-r1",
        },
        "profiles": [
            {
                "profile_id": IFLYTEK_ID, "name": "环境变量 讯飞 ASR", "provider": "iflytek",
                "protocol": "iflytek_ws", "base_url": "", "models": [], "default_model_id": "",
                "capabilities": ["live_transcribe_cloud"], "enabled": True, "timeout_sec": 45,
                "preset_id": "", "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
            },
            {
                "profile_id": LLM_ID, "name": "环境变量 LLM", "provider": "openai_compatible",
                "protocol": "chat_completions", "base_url": "https://llm.example/v1",
                "models": [{"model_id": "deepseek-r1", "display_name": "", "source": "migrated", "enabled": True, "capabilities": ["live_insight"]}],
                "default_model_id": "deepseek-r1", "capabilities": ["live_insight"], "enabled": True,
                "timeout_sec": 45, "preset_id": "", "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
            },
        ],
    }, ensure_ascii=False), encoding="utf-8")
    (secrets / "api_profiles.json").write_text(json.dumps({
        "schema_version": 1,
        "credentials": {
            IFLYTEK_ID: {"app_id": "app-1", "api_key": "key-1", "api_secret": "secret-1"},
            LLM_ID: {"api_key": "sk-llm"},
        },
    }), encoding="utf-8")


def test_contract_rejects_iflytek_provider_and_protocol():
    with pytest.raises(ProfileValidationError, match="无效的 API 提供商"):
        ApiProfile(profile_id="x", name="讯飞", provider="iflytek", protocol="chat_completions",
                   base_url="https://example.com/v1").normalized()
    with pytest.raises(ProfileValidationError, match="无效的 API 协议"):
        ApiProfile(profile_id="x", name="讯飞", provider="custom", protocol="iflytek_ws").normalized()


def test_migration_v2_purges_iflytek_rows_credentials_and_defaults(tmp_path, isolated_env):
    from services.api_profiles.service import MIGRATION_VERSION

    _write_legacy_store(tmp_path, migration_version=1)
    service = ApiProfileService(ApiProfileStore(tmp_path))

    profiles = service.list_profiles()

    assert [item["name"] for item in profiles] == ["环境变量 LLM"]
    metadata, secrets = service.store.read()
    assert all(row["provider"] != "iflytek" for row in metadata["profiles"])
    assert IFLYTEK_ID not in secrets["credentials"]
    assert LLM_ID in secrets["credentials"]
    assert "live_transcribe_cloud" not in metadata["defaults"]
    assert metadata["defaults"]["live_insight"] == f"{LLM_ID}:deepseek-r1"
    assert metadata["migration_version"] == MIGRATION_VERSION == 2


def test_migration_v2_is_idempotent(tmp_path, isolated_env):
    _write_legacy_store(tmp_path, migration_version=1)
    service = ApiProfileService(ApiProfileStore(tmp_path))
    service.list_profiles()
    before = (service.store.config_path.read_bytes(), service.store.secrets_path.read_bytes())
    service.list_profiles()
    service.list_profiles()
    after = (service.store.config_path.read_bytes(), service.store.secrets_path.read_bytes())
    assert before == after


def test_env_iflytek_variables_no_longer_import_profile(tmp_path, isolated_env, monkeypatch):
    monkeypatch.setenv("ASR_IFLYTEK_APP_ID", "app-1")
    monkeypatch.setenv("ASR_IFLYTEK_API_KEY", "key-1")
    monkeypatch.setenv("ASR_IFLYTEK_API_SECRET", "secret-1")
    service = ApiProfileService(ApiProfileStore(tmp_path))
    assert service.list_profiles() == []
    _, secrets = service.store.read()
    assert secrets["credentials"] == {}


def test_resolve_has_no_iflytek_placeholder_model(tmp_path, isolated_env):
    """协议没有模型列表时不再返回 iflytek-default 占位，而是报「没有可用模型」。"""
    service = ApiProfileService(ApiProfileStore(tmp_path))
    service.store.set_migration_version(99)
    profile = ApiProfile(
        profile_id="p1", name="无模型", provider="custom", protocol="chat_completions",
        base_url="https://example.com/v1", models=[], capabilities=["live_transcribe_cloud"],
    )
    # normalized() 会因「至少一个已启用模型」拒绝写入，说明占位逻辑已无存在意义
    with pytest.raises(ProfileValidationError, match="至少需要一个已启用模型"):
        service.store.upsert(profile, {"api_key": "k"}, is_new=True)


# ── DashScope 预设 ───────────────────────────────────────────


def test_qwen_preset_installs_with_both_transcribe_capabilities(tmp_path, isolated_env):
    from services.api_profiles.presets import get_preset
    from services.asr.cloud_asr import supports_live_cloud

    preset = get_preset("qwen_asr_flash")
    assert preset is not None
    assert preset.protocol == "qwen_audio_sse"
    assert preset.provider == "dashscope"
    assert set(preset.capabilities) == {"transcribe_cloud", "live_transcribe_cloud"}

    service = ApiProfileService(ApiProfileStore(tmp_path))
    result = service.create_from_preset("qwen_asr_flash", "sk-test")
    profile = service.get(result["profile_id"])
    assert profile.preset_id == "qwen_asr_flash"
    assert profile.default_model_id == "qwen-audio-3.0-asr-flash"
    assert supports_live_cloud(profile) is True
    assert service.store.defaults()["live_transcribe_cloud"].startswith(profile.profile_id + ":")
    assert service.store.defaults()["transcribe_cloud"].startswith(profile.profile_id + ":")
    # 直播与文件转写两条能力都能解析到该模型
    service.resolve("live_transcribe_cloud", profile.profile_id, "qwen-audio-3.0-asr-flash")
    service.resolve("transcribe_cloud", profile.profile_id, "qwen-audio-3.0-asr-flash")


def test_preset_list_contains_mimo_and_qwen_only(tmp_path, isolated_env):
    service = ApiProfileService(ApiProfileStore(tmp_path))
    ids = sorted(item["preset_id"] for item in service.list_presets())
    assert ids == ["mimo_asr", "qwen_asr_flash"]
    assert all("讯飞" not in item["name"] and "讯飞" not in item["description"] for item in service.list_presets())

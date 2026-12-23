# coding: utf-8
"""T8 回归：遗留 DOUYIN_LLM_BASE_URL 指向内网时，环境变量迁移跳过该条并写入版本号，配置子系统不再永久 422。"""

from __future__ import annotations

import logging
from unittest import mock

import pytest

from services.api_profiles import service as service_module
from services.api_profiles.service import ApiProfileService
from services.api_profiles.store import ApiProfileStore


@pytest.fixture
def _legacy_internal_llm_env(monkeypatch):
    monkeypatch.setenv("DOUYIN_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("DOUYIN_LLM_API_KEY", "sk-test-local")
    monkeypatch.setenv("DOUYIN_LLM_MODEL", "qwen2.5")
    monkeypatch.delenv("ASR_QWEN_API_KEY", raising=False)
    for name in ("ASR_IFLYTEK_APP_ID", "ASR_IFLYTEK_API_KEY", "ASR_IFLYTEK_API_SECRET"):
        monkeypatch.delenv(name, raising=False)


def _service(tmp_path) -> ApiProfileService:
    return ApiProfileService(ApiProfileStore(tmp_path))


def test_internal_base_url_is_skipped_and_version_written(tmp_path, caplog, _legacy_internal_llm_env):
    with mock.patch("services.asr.qwen_api_key.get_qwen_api_key", return_value=""), \
         caplog.at_level(logging.WARNING, logger="services.api_profiles.service"):
        service = _service(tmp_path)
        profiles = service.list_profiles()

    assert [item["name"] for item in profiles] == []
    metadata, _ = service.store.read()
    assert int(metadata["migration_version"]) >= 1
    assert "llm_env" in caplog.text
    assert "sk-test-local" not in caplog.text  # 日志不得包含凭证


def test_subsequent_calls_do_not_rerun_migration(tmp_path, _legacy_internal_llm_env):
    with mock.patch("services.asr.qwen_api_key.get_qwen_api_key", return_value=""):
        service = _service(tmp_path)
        service.list_profiles()
        with mock.patch.object(service, "_migrate_environment", side_effect=AssertionError("must not rerun")):
            assert service.list_profiles() == []
            assert service.model_options("live_insight") == []


def test_valid_env_still_migrates(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("DOUYIN_LLM_API_KEY", "sk-test-public")
    monkeypatch.setenv("DOUYIN_LLM_MODEL", "deepseek-r1")
    with mock.patch("services.asr.qwen_api_key.get_qwen_api_key", return_value=""):
        service = _service(tmp_path)
        profiles = service.list_profiles()
    llm = next(item for item in profiles if item["name"] == "环境变量 LLM")
    assert llm["base_url"] == "https://llm.example/v1"
    assert service.credentials(llm["profile_id"])["api_key"] == "sk-test-public"


def test_current_migration_version_constant_matches_store_marker(tmp_path):
    with mock.patch("services.asr.qwen_api_key.get_qwen_api_key", return_value=""):
        service = _service(tmp_path)
        service.list_profiles()
    metadata, _ = service.store.read()
    assert int(metadata["migration_version"]) == service_module.MIGRATION_VERSION == 2


def test_internal_base_url_failure_does_not_block_iflytek_cleanup(tmp_path, _legacy_internal_llm_env):
    """v1 单条失败不能阻断 v2：讯飞行仍被清理，版本号仍写到最高。"""
    import json

    config = tmp_path / "datas" / "config"
    config.mkdir(parents=True)
    (config / "api_profiles.json").write_text(json.dumps({
        "schema_version": 1, "migration_version": 0, "defaults": {},
        "profiles": [{
            "profile_id": "if-1", "name": "旧讯飞", "provider": "iflytek", "protocol": "iflytek_ws",
            "base_url": "", "models": [], "default_model_id": "", "capabilities": ["live_transcribe_cloud"],
            "enabled": True, "timeout_sec": 45, "preset_id": "", "created_at": "", "updated_at": "",
        }],
    }), encoding="utf-8")
    with mock.patch("services.asr.qwen_api_key.get_qwen_api_key", return_value=""):
        service = _service(tmp_path)
        assert service.list_profiles() == []
    metadata, _ = service.store.read()
    assert metadata["profiles"] == []
    assert int(metadata["migration_version"]) == service_module.MIGRATION_VERSION

# coding: utf-8
"""直播云转写 provider 与路由测试（阿里 DashScope qwen / 小米 MiMo，讯飞已移除）。"""

from __future__ import annotations

import importlib
from unittest import mock

import pytest

from services.api_profiles.models import ApiModel, ApiProfile
from services.api_profiles.service import ApiProfileService
from services.api_profiles.store import ApiProfileStore
from services.asr.base import ChunkInfo, TranscriptSegment
from services.asr.pcm_chunk import BYTES_PER_SECOND, build_wav
from services.transcribe.models import CloudProviderError

QWEN_MODEL = "qwen-audio-3.0-asr-flash"


def _chunk(path, index: int = 0, duration: float = 20.0) -> ChunkInfo:
    return ChunkInfo(
        index=index,
        path=str(path),
        wall_clock_start=0.0,
        stream_elapsed_start=0.0,
        duration=duration,
    )


def _write_chunk_wav(tmp_path, seconds: float, name: str = "chunk.wav"):
    path = tmp_path / name
    path.write_bytes(build_wav(b"\x00" * int(seconds * BYTES_PER_SECOND)))
    return path


def _dashscope_ok(text: str):
    resp = mock.Mock()
    resp.status_code = 200
    resp.json.return_value = {
        "output": {"choices": [{"message": {"content": [{"text": text}]}}]},
        "request_id": "req-1",
    }
    return resp


def _dashscope_error(status: int, message: str = "err"):
    resp = mock.Mock()
    resp.status_code = status
    resp.json.return_value = {"code": "InvalidApiKey", "message": message}
    resp.text = message
    return resp


# ── QwenLiveProvider ─────────────────────────────────────────


def test_qwen_live_transcribe_chunk_uses_sync_endpoint_and_monotonic_timeline(tmp_path):
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    wav = _write_chunk_wav(tmp_path, 20)
    provider = QwenLiveProvider(api_key="sk-test")
    calls: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
        calls.append({"url": url, "headers": headers, "json": json, "kwargs": kwargs})
        return _dashscope_ok("大家好。欢迎来到直播间。")

    with mock.patch("requests.post", side_effect=fake_post):
        segs = provider.transcribe_chunk(_chunk(wav, duration=20.0))

    assert len(calls) == 1
    call = calls[0]
    assert call["url"].endswith("/api/v1/services/aigc/multimodal-generation/generation")
    assert call["json"]["model"] == QWEN_MODEL
    uri = call["json"]["input"]["messages"][0]["content"][0]["input_audio"]["data"]
    assert uri.startswith("data:audio/wav;base64,")
    # 直播分片走非流式同步调用：不带 SSE 头，也不使用 stream=True
    assert "X-DashScope-SSE" not in call["headers"]
    assert not call["kwargs"].get("stream")
    assert call["headers"]["Authorization"] == "Bearer sk-test"

    assert segs and all(isinstance(s, TranscriptSegment) for s in segs)
    assert all(0.0 <= s.start <= s.end <= 20.0 for s in segs)
    starts = [s.start for s in segs]
    assert starts == sorted(starts)
    assert "".join(s.text for s in segs) == "大家好。欢迎来到直播间。"


def test_qwen_live_empty_or_missing_chunk_returns_empty_without_request(tmp_path):
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    provider = QwenLiveProvider(api_key="sk-test")
    assert provider.transcribe_chunk(_chunk(tmp_path / "nope.wav")) == []
    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"\x00" * 10)
    with mock.patch("requests.post", side_effect=AssertionError("不应发起请求")):
        assert provider.transcribe_chunk(_chunk(empty)) == []


def test_qwen_live_retries_on_429_then_succeeds(tmp_path):
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    wav = _write_chunk_wav(tmp_path, 20)
    provider = QwenLiveProvider(api_key="sk-test")
    responses = [_dashscope_error(429, "Throttling"), _dashscope_ok("重试成功。")]
    with mock.patch("requests.post", side_effect=responses), \
         mock.patch("services.asr.providers.qwen_audio_flash._RETRY_BASE_DELAY", 0.01):
        segs = provider.transcribe_chunk(_chunk(wav))
    assert "".join(s.text for s in segs) == "重试成功。"


def test_qwen_live_reports_invalid_key(tmp_path):
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    wav = _write_chunk_wav(tmp_path, 20)
    provider = QwenLiveProvider(api_key="sk-test")
    with mock.patch("requests.post", return_value=_dashscope_error(401, "Invalid API-key")):
        with pytest.raises(CloudProviderError, match="API Key 无效"):
            provider.transcribe_chunk(_chunk(wav))


def test_qwen_live_transcribe_file_is_noop():
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    provider = QwenLiveProvider(api_key="sk-test")
    assert list(provider.transcribe_file("any.wav")) == []
    provider.close()


# ── CloudASREngine 路由 ──────────────────────────────────────


def _service(tmp_path) -> ApiProfileService:
    service = ApiProfileService(ApiProfileStore(tmp_path))
    service.store.set_migration_version(99)  # 跳过所有迁移，测试只关心路由
    return service


def _patch_service(monkeypatch, service):
    import services.api_profiles as pkg

    monkeypatch.setattr("services.api_profiles.service.get_api_profile_service", lambda: service, raising=False)
    monkeypatch.setattr(pkg, "get_api_profile_service", lambda: service, raising=False)


def _qwen_profile(profile_id: str = "qwen-1") -> ApiProfile:
    return ApiProfile(
        profile_id=profile_id,
        name="DashScope 音频",
        provider="dashscope",
        protocol="qwen_audio_sse",
        base_url="https://dashscope.aliyuncs.com",
        models=[ApiModel(QWEN_MODEL, "", "custom", True, ["live_transcribe_cloud", "transcribe_cloud"])],
        default_model_id=QWEN_MODEL,
        capabilities=["live_transcribe_cloud", "transcribe_cloud"],
        enabled=True,
    )


def test_router_selects_qwen_live_provider_for_qwen_audio_sse(tmp_path, monkeypatch):
    from services.asr.cloud_asr import CloudASREngine
    from services.asr.config import ASRConfig
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    service = _service(tmp_path)
    service.store.upsert(_qwen_profile(), {"api_key": "sk-test"}, is_new=True)
    _patch_service(monkeypatch, service)

    cfg = ASRConfig()
    cfg.api_profile_id = "qwen-1"
    engine = CloudASREngine(cfg)
    provider = engine._get_provider()
    assert isinstance(provider, QwenLiveProvider)
    assert provider.api_key == "sk-test"
    assert provider.model_id == QWEN_MODEL
    assert cfg.cloud_provider == "qwen"


def test_router_falls_back_to_default_live_profile_when_id_empty(tmp_path, monkeypatch):
    from services.asr.cloud_asr import CloudASREngine
    from services.asr.config import ASRConfig
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider

    service = _service(tmp_path)
    service.store.upsert(_qwen_profile(), {"api_key": "sk-test"}, is_new=True)
    service.store.set_default("live_transcribe_cloud", "qwen-1", QWEN_MODEL)
    _patch_service(monkeypatch, service)

    cfg = ASRConfig()
    cfg.api_profile_id = ""
    engine = CloudASREngine(cfg)
    engine.prepare()
    assert isinstance(engine._provider, QwenLiveProvider)


def test_router_selects_mimo_live_provider_for_preset(tmp_path, monkeypatch):
    from services.asr.cloud_asr import CloudASREngine
    from services.asr.config import ASRConfig
    from services.asr.providers.mimo_asr import MimoLiveProvider

    service = _service(tmp_path)
    result = service.create_from_preset("mimo_asr", "mk-key")
    _patch_service(monkeypatch, service)

    cfg = ASRConfig()
    cfg.api_profile_id = result["profile_id"]
    engine = CloudASREngine(cfg)
    assert isinstance(engine._get_provider(), MimoLiveProvider)
    assert cfg.cloud_provider == "mimo"


def test_legacy_mimo_install_gains_live_capability_without_rekey(tmp_path):
    """旧版 MiMo 预设只有音频转写时，读模型目录应自动补上直播云转写，无需重填 Key。"""
    service = _service(tmp_path)
    service.store.set_migration_version(2)
    legacy = ApiProfile(
        profile_id="mimo-legacy",
        name="MiMo-V2.5-ASR",
        provider="openai_compatible",
        protocol="chat_completions",
        base_url="https://api.xiaomimimo.com/v1",
        models=[ApiModel("mimo-v2.5-asr", "", "custom", True, ["transcribe_cloud"])],
        default_model_id="mimo-v2.5-asr",
        capabilities=["transcribe_cloud"],
        preset_id="mimo_asr",
    )
    service.store.upsert(legacy, {"api_key": "old-key"}, is_new=True)

    options = service.model_options("live_transcribe_cloud")
    assert any(item["model_id"] == "mimo-v2.5-asr" for item in options)
    profile = service.get("mimo-legacy")
    assert "live_transcribe_cloud" in profile.capabilities
    assert "live_transcribe_cloud" in profile.models[0].capabilities
    assert service.credentials("mimo-legacy")["api_key"] == "old-key"


def test_router_rejects_manual_chat_completions(tmp_path, monkeypatch):
    from services.asr.cloud_asr import CloudASREngine
    from services.asr.config import ASRConfig

    service = _service(tmp_path)
    profile = ApiProfile(
        profile_id="manual-live",
        name="手动配置",
        provider="openai_compatible",
        protocol="chat_completions",
        base_url="https://example.com/v1",
        models=[ApiModel("m1", "", "custom", True, ["live_transcribe_cloud"])],
        default_model_id="m1",
        capabilities=["live_transcribe_cloud"],
        enabled=True,
    )
    service.store.upsert(profile, {"api_key": "k"}, is_new=True)
    _patch_service(monkeypatch, service)

    cfg = ASRConfig()
    cfg.api_profile_id = "manual-live"
    with pytest.raises(ValueError, match="不支持直播转写协议"):
        CloudASREngine(cfg).prepare()


def test_router_without_any_live_profile_raises_readable_error(tmp_path, monkeypatch):
    from services.api_profiles.models import ProfileValidationError
    from services.asr.cloud_asr import CloudASREngine
    from services.asr.config import ASRConfig

    service = _service(tmp_path)
    _patch_service(monkeypatch, service)
    cfg = ASRConfig()
    with pytest.raises(ProfileValidationError, match="live_transcribe_cloud"):
        CloudASREngine(cfg).prepare()


def test_cloud_engine_propagates_provider_error_per_chunk(tmp_path, monkeypatch):
    from services.asr.cloud_asr import CloudASREngine
    from services.asr.config import ASRConfig

    service = _service(tmp_path)
    service.store.upsert(_qwen_profile(), {"api_key": "sk-test"}, is_new=True)
    _patch_service(monkeypatch, service)

    wav = _write_chunk_wav(tmp_path, 20)
    cfg = ASRConfig()
    cfg.api_profile_id = "qwen-1"
    engine = CloudASREngine(cfg)
    with mock.patch("requests.post", return_value=_dashscope_error(401)):
        with pytest.raises(CloudProviderError) as error:
            engine.transcribe_chunk(_chunk(wav))
        assert error.value.code == "authentication_failed"


def test_supports_live_cloud_matrix():
    from services.asr.cloud_asr import supports_live_cloud

    assert supports_live_cloud(_qwen_profile()) is True
    mimo = ApiProfile(
        profile_id="p", name="MiMo", provider="openai_compatible", protocol="chat_completions",
        base_url="https://api.xiaomimimo.com/v1",
        models=[ApiModel("mimo-v2.5-asr", "", "custom", True, [])],
        default_model_id="mimo-v2.5-asr", capabilities=["live_transcribe_cloud"], preset_id="mimo_asr",
    )
    assert supports_live_cloud(mimo) is True
    manual = ApiProfile(
        profile_id="m", name="手动", provider="openai_compatible", protocol="chat_completions",
        base_url="https://example.com/v1", models=[ApiModel("x", "", "custom", True, [])],
        default_model_id="x", capabilities=["live_transcribe_cloud"],
    )
    assert supports_live_cloud(manual) is False


# ── 讯飞已彻底移除 ───────────────────────────────────────────


def test_iflytek_provider_module_removed():
    assert importlib.util.find_spec("services.asr.providers.iflytek") is None


def test_asr_config_has_no_iflytek_fields(monkeypatch):
    from services.asr.config import ASRConfig

    monkeypatch.setenv("ASR_IFLYTEK_APP_ID", "x")
    cfg = ASRConfig.from_env()
    assert not any(name.startswith("iflytek") for name in vars(cfg))
    assert cfg.cloud_provider == ""

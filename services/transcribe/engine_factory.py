# coding: utf-8
"""音频转写 —— 离线引擎选择与严格异常契约。


- ``auto`` 仅在本地引擎（sherpa / whisper）间选择，绝不返回云引擎；
- 未就绪时抛 ``EngineNotReadyError``，并向调用方提供可操作的缺项提示。
"""

from __future__ import annotations

import copy
import importlib.util
import threading
import time
from typing import Optional

from services.asr.config import ASRConfig

from .media_tools import find_media_tool
from .models import EngineNotReadyError

# 能力探测结果模块级缓存 TTL（秒）：避免每个请求重复 6 次磁盘探测（V2 §9.2）
_CAPABILITIES_TTL = 60.0
_capabilities_lock = threading.Lock()
_capabilities_cache: dict = {}  # {"ts": float, "data": dict}


def _faster_whisper_installed() -> bool:
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


def _sherpa_installed() -> bool:
    try:
        return importlib.util.find_spec("sherpa_onnx") is not None
    except Exception:
        return False


def _sherpa_ready() -> tuple[bool, str]:
    if not _sherpa_installed():
        return False, "sherpa-onnx 未安装"
    try:
        from services.asr.providers.sherpa_onnx import is_sherpa_ready
        if is_sherpa_ready(ASRConfig.from_env()):
            return True, "sherpa 模型就绪"
        return False, "sherpa 模型未就绪（缺少 SenseVoice 或 silero_vad 模型）"
    except Exception as e:
        return False, f"sherpa 探测失败: {e}"


def _whisper_cached_models() -> dict:
    try:
        from services.asr.local_whisper import is_model_cached
        models_dir = ASRConfig.from_env().models_dir
        return {
            m: is_model_cached(m, models_dir)
            for m in ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")
        }
    except Exception:
        return {}


def _whisper_target_ready(whisper_model: Optional[str]) -> bool:
    """判断 whisper 目标模型是否已缓存（auto 模式下不静默下载大模型）。

    目标模型与实际加载保持一致（local_whisper.effective_whisper_model）：
    显式指定 > ``cfg.whisper_model_final`` > 自动选型（CUDA→large-v3 / CPU→medium），
    避免 CUDA 机器上校验通过但实际加载 large-v3 导致静默下载数 GB 模型。
    """
    if not _faster_whisper_installed():
        return False
    cached = _whisper_cached_models()
    from services.asr.local_whisper import effective_whisper_model
    target = effective_whisper_model(ASRConfig.from_env(), requested_model=whisper_model)
    return bool(cached.get(target))


def get_engine_capabilities(use_cache: bool = True) -> dict:
    """返回 ffmpeg/ffprobe、本地引擎与模型缓存能力（V2 §9.2 / §12）。

    结果带 60 秒 TTL 模块级缓存（避免每请求重复 6 次磁盘探测）；
    ``use_cache=False`` 强制重新探测（测试/缓存失效场景用）。
    """
    global _capabilities_cache
    now = time.monotonic()
    if use_cache:
        with _capabilities_lock:
            cached = _capabilities_cache.get("data")
            if cached is not None and now - _capabilities_cache.get("ts", 0.0) < _CAPABILITIES_TTL:
                return copy.deepcopy(cached)

    sherpa_ready, sherpa_reason = _sherpa_ready()
    whisper_installed = _faster_whisper_installed()
    cached_models = _whisper_cached_models() if whisper_installed else {}

    if whisper_installed:
        if _whisper_target_ready(None):
            whisper_ready, whisper_reason = True, "faster-whisper 可用，目标模型已缓存"
        else:
            whisper_ready, whisper_reason = False, "faster-whisper 可用，但目标模型未缓存"
    else:
        whisper_ready, whisper_reason = False, "faster-whisper 未安装"

    recommended = "sherpa" if sherpa_ready else ("whisper" if whisper_ready else None)
    qwen_ready, qwen_reason = _qwen_key_ready()
    mimo_ready, mimo_reason = _mimo_preset_ready()

    data = {
        "ffmpeg_available": find_media_tool("ffmpeg") is not None,
        "ffprobe_available": find_media_tool("ffprobe") is not None,
        "recommended_engine": recommended,
        "engines": {
            "sherpa": {"ready": sherpa_ready, "reason": sherpa_reason},
            "whisper": {
                "ready": whisper_ready,
                "reason": whisper_reason,
                "cached_models": cached_models,
            },
            "qwen": {"ready": qwen_ready, "reason": qwen_reason},
            "mimo": {"ready": mimo_ready, "reason": mimo_reason},
        },
        "cloud_media_available": False,
    }

    with _capabilities_lock:
        _capabilities_cache = {"ts": time.monotonic(), "data": data}
    return data


def invalidate_capabilities_cache() -> None:
    """强制下一轮能力探测重新执行（API Key 热更新后调用，保证立即生效）。"""
    global _capabilities_cache
    with _capabilities_lock:
        _capabilities_cache = {}


def _build_sherpa() -> tuple[str, object]:
    from services.asr.providers.sherpa_onnx import SherpaOnnxEngine
    return "sherpa", SherpaOnnxEngine(ASRConfig.from_env(), precision="final")


def _build_whisper(whisper_model: Optional[str]) -> tuple[str, object]:
    from services.asr.local_whisper import LocalWhisperEngine
    cfg = ASRConfig.from_env()
    if whisper_model:
        cfg.whisper_model_final = whisper_model
    return "whisper", LocalWhisperEngine(cfg, precision="final")


def _qwen_key_ready() -> tuple[bool, str]:
    """qwen 云引擎就绪状态：仅依赖 API Key 是否已配置（不回显凭证内容）。"""
    try:
        from services.api_profiles import get_api_profile_service

        if get_api_profile_service().model_options("transcribe_cloud"):
            return True, "配置中心已有可用 qwen 音频模型"
        from services.asr.qwen_api_key import qwen_api_key_configured
        if qwen_api_key_configured():
            return True, "qwen-audio API Key 已配置"
        return False, "qwen-audio API Key 未配置（在转写页填写并确认）"
    except Exception as e:
        return False, f"qwen 配置探测失败: {e}"


def _mimo_preset_ready() -> tuple[bool, str]:
    """mimo 云引擎就绪状态：仅认可预设来源的 Profile（模型专用流程）。"""
    try:
        from services.api_profiles import get_api_profile_service

        service = get_api_profile_service()
        profile = service.find_preset_profile("mimo_asr")
        if profile is None:
            return False, "未安装 MiMo 预设（可在配置中心一键添加，仅需 API Key）"
        if not profile.enabled:
            return False, "MiMo 预设已停用，请在配置中心启用"
        key = service.credentials(profile.profile_id).get("api_key", "").strip()
        if not key:
            return False, "MiMo 预设缺少 API Key，请在配置中心更新"
        return True, "MiMo-V2.5-ASR 预设已就绪"
    except Exception as e:
        return False, f"mimo 配置探测失败: {e}"


def resolve_engine(
    requested: str,
    whisper_model: Optional[str] = None,
    api_profile_id: str = "",
    api_model_id: str = "",
) -> tuple[str, object]:
    """解析并实例化引擎，返回 ``(engine_name, engine_instance)``。

    ``engine_name`` 取值为 ``"whisper"`` / ``"sherpa"`` / ``"qwen_audio_flash"`` / ``"mimo_asr"``；
    ``auto`` 仅在本地引擎间选择，绝不自动选择云引擎（V2 §9.2 / §18.3）。
    未就绪抛 ``EngineNotReadyError``（含可操作的缺项提示）。
    """
    if requested == "auto":
        ready, _reason = _sherpa_ready()
        if ready:
            return _build_sherpa()
        if _whisper_target_ready(whisper_model):
            return _build_whisper(whisper_model)
        raise EngineNotReadyError(
            "没有可用的本地引擎：sherpa 模型未就绪，且 whisper 目标模型未缓存",
            code="no_local_engine_ready",
        )

    if requested == "sherpa":
        ready, reason = _sherpa_ready()
        if not ready:
            raise EngineNotReadyError(reason)
        return _build_sherpa()

    if requested in ("whisper", "local"):
        if not _faster_whisper_installed():
            raise EngineNotReadyError("faster-whisper 未安装")
        # 目标模型必须已缓存：禁止创建任务后静默下载数 GB 模型（V2 §9.2）
        try:
            from services.asr.local_whisper import effective_whisper_model, is_model_cached
            cfg = ASRConfig.from_env()
            target = effective_whisper_model(cfg, requested_model=whisper_model)
            cached = bool(is_model_cached(target, cfg.models_dir))
        except Exception:
            cached = False
            target = whisper_model or "medium"
        if not cached:
            raise EngineNotReadyError(
                f"whisper 模型 {target} 未缓存，请先下载模型后再创建任务（禁止静默下载数 GB 模型）"
            )
        return _build_whisper(whisper_model)

    if requested == "qwen_audio_flash":
        if api_profile_id:
            from services.api_profiles import get_api_profile_service
            from services.asr.providers.qwen_audio_flash import QwenAudioFlashEngine

            service = get_api_profile_service()
            try:
                profile, model = service.resolve("transcribe_cloud", api_profile_id, api_model_id)
            except ValueError as exc:
                raise EngineNotReadyError(str(exc)) from exc
            if profile.protocol != "qwen_audio_sse":
                raise EngineNotReadyError("所选 API 不支持 qwen 音频转写协议")
            key = service.credentials(profile.profile_id).get("api_key", "")
            return "qwen_audio_flash", QwenAudioFlashEngine(
                api_key=key, model_id=model.model_id, base_url=profile.base_url
            )
        ready, reason = _qwen_key_ready()
        if not ready:
            raise EngineNotReadyError(reason)
        from services.asr.providers.qwen_audio_flash import QwenAudioFlashEngine
        return "qwen_audio_flash", QwenAudioFlashEngine()

    if requested == "mimo_asr":
        # mimo 引擎只接受预设来源的 Profile：选中该模型即固定走分片转写专属流程，
        # 手动创建的通用配置（即便同端点同模型）不被接受
        ready, reason = _mimo_preset_ready()
        if not ready:
            raise EngineNotReadyError(reason)
        from services.api_profiles import get_api_profile_service
        from services.asr.providers.mimo_asr import MimoAsrEngine

        service = get_api_profile_service()
        profile = service.find_preset_profile("mimo_asr")
        if profile is None or profile.protocol != "chat_completions":
            raise EngineNotReadyError("请使用 MiMo 预设配置（配置中心一键添加）")
        if api_profile_id and api_profile_id != profile.profile_id:
            other = service.get(api_profile_id)
            if other.preset_id != "mimo_asr":
                raise EngineNotReadyError("mimo_asr 引擎仅支持 MiMo 预设配置，请在转写页使用预设入口")
        key = service.credentials(profile.profile_id).get("api_key", "")
        return "mimo_asr", MimoAsrEngine(
            api_key=key,
            model_id=profile.default_model_id or "mimo-v2.5-asr",
            base_url=profile.base_url,
        )

    raise EngineNotReadyError(f"未知引擎: {requested}")

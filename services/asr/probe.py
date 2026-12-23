# coding: utf-8
"""环境探测：CUDA、ffmpeg、Whisper 加载状态等，辅助引擎模式决策。"""

from __future__ import annotations

import os
import ctypes
import ctypes.util
from typing import Optional

from loguru import logger

# ────────────────────────────────────────────────────────────
# 模块级缓存
# ────────────────────────────────────────────────────────────
_CUDA_AVAILABLE: Optional[bool] = None
_FFMPEG_PATH: Optional[str] = None


def probe_cuda() -> bool:
    """探测 CUDA 是否可用。

    尝试加载 ``nvcuda.dll``（Windows）或 ``libcuda.so``（Linux）。
    失败时捕获所有异常并返回 ``False``。
    """
    global _CUDA_AVAILABLE
    if _CUDA_AVAILABLE is not None:
        return _CUDA_AVAILABLE

    try:
        if os.name == "nt":
            # Windows：检查 nvcuda.dll
            path = ctypes.util.find_library("nvcuda")
            if path is None:
                path = "nvcuda.dll"
            _CUDA_AVAILABLE = bool(ctypes.CDLL(path))
        else:
            # Linux / macOS
            path = ctypes.util.find_library("cuda")
            if path is None:
                path = "libcuda.so"
            _CUDA_AVAILABLE = bool(ctypes.CDLL(path))
    except Exception:
        _CUDA_AVAILABLE = False

    logger.debug(f"[探针] CUDA 可用: {_CUDA_AVAILABLE}")
    return _CUDA_AVAILABLE


def _find_ffmpeg() -> Optional[str]:
    """查找 ffmpeg 可执行路径。

    优先使用项目内嵌的 ffmpeg（通过 ``utils.ffmpeg.find_ffmpeg``），
    回退到 ``shutil.which``。
    """
    global _FFMPEG_PATH
    if _FFMPEG_PATH is not None:
        return _FFMPEG_PATH

    # 尝试项目内嵌 ffmpeg
    try:
        from utils.ffmpeg import find_ffmpeg

        path = find_ffmpeg()
        if path:
            _FFMPEG_PATH = path
            return path
    except Exception:
        pass

    # 回退 PATH 查找
    import shutil
    path = shutil.which("ffmpeg")
    _FFMPEG_PATH = path
    return path


def _get_ct2_version() -> str:
    """返回 ctranslate2 版本字符串，导入失败返回空。"""
    try:
        import ctranslate2
        return str(ctranslate2.__version__)
    except ImportError:
        return ""


def _is_turbo_supported() -> bool:
    """ctranslate2 >= 4.4 才支持 large-v3-turbo 模型。"""
    try:
        import ctranslate2
        ver = tuple(int(x) for x in str(ctranslate2.__version__).split(".")[:2])
        return ver >= (4, 4)
    except (ImportError, ValueError):
        return False


def get_asr_status() -> dict:
    """返回 ASR 模块当前运行环境的综合状态。"""
    cuda_ok = probe_cuda()
    ffmpeg_path = _find_ffmpeg()
    turbo_ok = _is_turbo_supported()

    # sherpa-onnx 可用性（惰性探测，导入失败视为不可用）
    sherpa_available = False
    sherpa_ready = False
    sherpa_streaming_ready = False
    try:
        import importlib
        sherpa_available = importlib.util.find_spec("sherpa_onnx") is not None
        if sherpa_available:
            from services.asr.config import ASRConfig as _Cfg
            from services.asr.providers.sherpa_onnx import (
                is_sherpa_ready, is_sherpa_streaming_ready,
            )
            _cfg = _Cfg.from_env()
            sherpa_ready = is_sherpa_ready(_cfg)
            sherpa_streaming_ready = is_sherpa_streaming_ready(_cfg)
    except Exception:
        pass

    # 推荐模式：sherpa 中文模型就绪时优先（无 CUDA 的 CPU 机器上质量与速度均优于 whisper）
    if sherpa_ready:
        recommended = "sherpa"
    elif cuda_ok:
        recommended = "local"
    elif ffmpeg_path:
        recommended = "cpu_tiny"
    else:
        recommended = "cloud"

    # Whisper 加载状态（惰性探测）
    whisper_loaded = False
    try:
        import importlib
        whisper_loaded = importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        pass

    # 读取配置中的并发数
    max_concurrent = 3
    default_model_rough = "medium"
    try:
        from services.asr.config import ASRConfig, WHISPER_MODELS
        cfg = ASRConfig.from_env()
        max_concurrent = cfg.max_concurrent
        default_model_rough = cfg.whisper_model
    except Exception:
        WHISPER_MODELS = ("", "tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")

    # 可用模型列表：不支持 turbo 时剔除
    available_models = [m for m in WHISPER_MODELS if m and (m != "large-v3-turbo" or turbo_ok)]

    return {
        "cuda_available": cuda_ok,
        "ffmpeg_path": ffmpeg_path,
        "recommended_mode": recommended,
        "whisper_loaded": whisper_loaded,
        "sherpa_available": sherpa_available,
        "sherpa_ready": sherpa_ready,
        "sherpa_streaming_ready": sherpa_streaming_ready,
        "active_sessions": 0,
        "max_concurrent": max_concurrent,
        "ctranslate2_version": _get_ct2_version(),
        "turbo_supported": turbo_ok,
        "available_models": available_models,
        "default_model_rough": default_model_rough,
        "cached_models": _probe_cached_models(),
    }


def _probe_cached_models() -> dict[str, bool]:
    """返回各模型是否已缓存在本地的字典。"""
    try:
        from services.asr.local_whisper import is_model_cached
        from services.asr.config import ASRConfig

        models_dir = ASRConfig.from_env().models_dir
        return {
            m: is_model_cached(m, models_dir)
            for m in ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")
        }
    except Exception:
        return {}

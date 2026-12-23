# coding: utf-8
"""ASR 配置：环境变量驱动，提供单例配置实例。"""

from __future__ import annotations

import os
from dataclasses import dataclass

# ── 支持的 Whisper 模型列表 ─────────────────────────────────
# 空字符串 = 默认（粗转→环境变量 ASR_WHISPER_MODEL / 精转→自动逻辑）
WHISPER_MODELS = ("", "tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")


@dataclass
class ASRConfig:
    """ASR 模块所有可配置项，支持从环境变量覆盖。"""

    # ── 本地 Whisper 参数 ───────────────────────────────────
    whisper_model: str = "medium"
    whisper_model_final: str = ""
    """下播精转模型覆盖；空 = 自动（CUDA→large-v3 / CPU→medium）。"""
    whisper_device: str = "auto"  # auto|cuda|cpu
    whisper_compute_type: str = "auto"

    # ── sherpa-onnx（本地中文引擎） ──────────────────────────
    sherpa_model_root: str = ""
    """sherpa 模型根目录；空 = <models_dir>/sherpa。"""
    sherpa_streaming: bool = False
    """是否启用 streaming paraformer 流式粗转（方案阶段 2，默认关闭）。"""
    sherpa_num_threads: int = 4
    """onnxruntime 推理线程数。"""

    # ── 云端提供商 ──────────────────────────────────────────
    cloud_provider: str = ""
    """运行期由 CloudASREngine 按 API Profile 协议写入（"qwen" / "mimo"），仅作诊断展示。"""
    api_profile_id: str = ""
    api_model_id: str = ""

    # ── 资源控制 ────────────────────────────────────────────
    max_concurrent: int = 3
    """引擎并发转录数上限。"""
    cloud_request_budget: float = 60.0
    """直播云端单分片请求与重试的时间预算（秒）。"""
    cloud_shutdown_budget: float = 90.0
    """停止后不再开始新分片识别的最长排空预算（秒）。"""

    # ── 存储与清理 ──────────────────────────────────────────
    models_dir: str = "datas/asr_models"

    # ── 以下为运行时装载的引用，不参与序列化 ────────────────

    @classmethod
    def from_env(cls) -> "ASRConfig":
        """从环境变量读取 ``ASR_*`` 配置，缺省值使用类默认值。"""
        return cls(
            whisper_model=os.environ.get("ASR_WHISPER_MODEL", cls.whisper_model),
            whisper_model_final=os.environ.get("ASR_WHISPER_MODEL_FINAL", cls.whisper_model_final),
            whisper_device=os.environ.get("ASR_WHISPER_DEVICE", cls.whisper_device),
            whisper_compute_type=os.environ.get("ASR_WHISPER_COMPUTE_TYPE", cls.whisper_compute_type),
            sherpa_model_root=os.environ.get("ASR_SHERPA_MODEL_ROOT", cls.sherpa_model_root),
            sherpa_streaming=os.environ.get("ASR_SHERPA_STREAMING", "false").lower() == "true",
            sherpa_num_threads=int(os.environ.get("ASR_SHERPA_NUM_THREADS", str(cls.sherpa_num_threads))),
            cloud_provider=os.environ.get("ASR_CLOUD_PROVIDER", cls.cloud_provider),
            max_concurrent=int(os.environ.get("ASR_MAX_CONCURRENT", str(cls.max_concurrent))),
            cloud_request_budget=max(1.0, float(os.environ.get("ASR_CLOUD_REQUEST_BUDGET", cls.cloud_request_budget))),
            cloud_shutdown_budget=max(1.0, float(os.environ.get("ASR_CLOUD_SHUTDOWN_BUDGET", cls.cloud_shutdown_budget))),
            models_dir=os.environ.get("ASR_MODELS_DIR", cls.models_dir),
        )

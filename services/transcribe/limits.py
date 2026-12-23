# coding: utf-8
"""音频转写 —— 云端引擎成本保护上限（单一事实来源）。

qwen / mimo 云引擎均内置自动分片、支持长音频，这里的时长上限只是成本保护
（2 小时 ≈ mimo 1 元）。三处校验共用本模块，避免各写一份 ``7200``：

- ``web_server.api_transcribe_create``：创建任务时按 ffprobe 时长做第一次校验；
- ``workflow_runner._validate_cloud_media_limits``：工作流派发前按清单项时长校验；
- ``runner.run_task``：提取音频后按真实 WAV 时长做第二次校验（源文件时长未知时的兜底，
  超限直接 failed，不解析引擎、不向云端上传任何音频）。

所有判定在调用时读取 ``CLOUD_MAX_DURATION_SEC``，测试可 monkeypatch 本模块属性。
"""

from __future__ import annotations

from typing import Optional

from .models import TranscribeError

# 云端转写引擎集合（与 runner._is_cloud_task / 创建路由口径一致）
CLOUD_ENGINES = frozenset({"qwen_audio_flash", "mimo_asr"})

# 云端转写单文件时长上限（秒），默认 2 小时
CLOUD_MAX_DURATION_SEC = 7_200.0

_ENGINE_LABELS = {"qwen_audio_flash": "qwen-audio", "mimo_asr": "MiMo"}


class MediaTooLongError(TranscribeError):
    """媒体时长超过云端成本保护上限。"""

    code = "media_too_long"


def exceeds_cloud_duration_limit(engine: str, duration_sec: Optional[float]) -> bool:
    """引擎为云端、时长已知且超过上限时返回 True；本地引擎或时长未知返回 False。"""
    if engine not in CLOUD_ENGINES or duration_sec is None:
        return False
    try:
        return float(duration_sec) > CLOUD_MAX_DURATION_SEC
    except (TypeError, ValueError):
        return False


def cloud_duration_limit_message(engine: str, duration_sec: float) -> str:
    """面向用户的超限提示（含引擎名、上限小时数与当前时长）。"""
    label = _ENGINE_LABELS.get(engine, engine)
    limit_hours = f"{CLOUD_MAX_DURATION_SEC / 3600:g}"
    return (
        f"{label} 转写仅支持 ≤{limit_hours} 小时音频（当前 {duration_sec / 3600:.1f} 小时），"
        "超长视频请先截取片段。"
    )


def ensure_within_cloud_duration_limit(engine: str, duration_sec: Optional[float]) -> None:
    """超限抛 ``MediaTooLongError``（runner 用：任务 failed 且不触碰云端）。"""
    if exceeds_cloud_duration_limit(engine, duration_sec):
        raise MediaTooLongError(cloud_duration_limit_message(engine, float(duration_sec)))

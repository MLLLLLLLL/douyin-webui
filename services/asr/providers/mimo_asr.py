# coding: utf-8
"""mimo-v2.5-asr 云端文件转写引擎（OpenAI chat completions 协议，长音频自动分片）。

官方规格（mimo.mi.com）：
- 仅支持 wav/mp3；Base64 编码后 ≤10MB（16kHz/16bit/mono WAV 约 3.9 分钟）；
- 上下文 8K tokens（约 9.5 分钟音频），RPM=100、TPM=10K；
- 同步请求/响应（无流式音频输入），不返回句子时间戳，不支持 Prompt 上下文。

本引擎**内置长音频分片**——把提取出的整段 WAV 在内存中切成
180 秒/片（相邻片重叠 1 秒），逐片串行调用后按全局时间轴拼接，
用户提交任意时长视频即可转写。串行调用天然满足 RPM/TPM 限额。
``QwenAudioFlashEngine`` 复用同一套分片模式（片长参数不同），
切片/去重/时间轴切句的共享实现位于 ``services/asr/pcm_chunk.py``。

- 切片：直接切 PCM 字节并重写 WAV 头，不依赖 ffmpeg 子进程；
- 时间轴：片内按字符占比均分，片间按 ``片序号 × 步长`` 偏移；
- 重叠去重：相邻片文本做首尾公共重叠匹配，裁掉重复部分；
- 取消：每片调用前检查取消信号；429 指数退避重试最多 2 次；
- 安全：日志与错误消息对 API Key 脱敏。
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

from services.asr.pcm_chunk import (
    BYTES_PER_SECOND as _BYTES_PER_SECOND,
    WAV_HEADER_BYTES as _WAV_HEADER_BYTES,
    pcm_data_uri as _pcm_data_uri,
    read_wav_pcm as _read_wav_pcm,
    sentence_windows as _sentence_windows,
    split_pcm as _split_pcm_shared,
    split_sentences_to_records as _split_sentences_to_records,
    strip_overlap as _strip_overlap,
)
from services.transcribe.models import CloudProviderError, TranscriptRecord
from .live_budget import can_retry, check_budget, request_timeouts, retry_sleep

logger = logging.getLogger(__name__)

_BASE_URL = "https://api.xiaomimimo.com/v1"
_MODEL = "mimo-v2.5-asr"

# ── 分片参数 ────────────────────────────────────────────────
_CHUNK_DURATION_SEC = 180
"""每片时长（秒）：180s × 32KB/s = 5.76MB，Base64 后 7.7MB，低于 10MB 上限。"""
_CHUNK_OVERLAP_SEC = 1
"""相邻片重叠（秒）：避免句子被拦腰切断丢字，重叠文本做去重。"""

# 音频格式常量（_BYTES_PER_SECOND / _WAV_HEADER_BYTES）与切片、去重、
# 时间轴切句函数由 services/asr/pcm_chunk.py 共享模块导入（见文件头）。

# 请求超时（秒）：(connect, read)
_TIMEOUTS = (10, 300)
# 429 退避重试：基数（秒）与最大次数
_RETRY_BASE_DELAY = 2.0
_MAX_429_RETRIES = 2

# 离散进度阶段（总进度区间 0.25~0.90 内）
_STAGE_ENCODE = 0.30
_STAGE_STREAM_START = 0.35
_STAGE_STREAM_END = 0.90


class MimoAsrEngine:
    """mimo-v2.5-asr 本地 WAV 分片转写引擎（模型专用预设流程）。"""

    # 引擎短标识（engine_factory 与任务元数据使用）
    engine_name = "mimo_asr"

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_id: str = _MODEL,
        base_url: str = "",
    ):
        self.api_key = (api_key or "").strip()
        self.model_id = (model_id or "").strip() or _MODEL
        base = (base_url or "").strip().rstrip("/")
        if base:
            # 自定义 Base URL 必须先通过统一 SSRF 校验（拒绝内网/环回/元数据地址）
            from services.api_profiles.models import ProfileValidationError
            from services.api_profiles.security import validate_public_http_url

            try:
                base = validate_public_http_url(base, field_name="API Base URL")
            except ProfileValidationError as exc:
                raise CloudProviderError(f"API 地址不受支持: {exc}") from exc
        self.completions_url = (
            base + "/chat/completions" if base else _BASE_URL + "/chat/completions"
        )
        if not self.api_key:
            raise CloudProviderError(
                "MiMo API Key 未配置，请先在配置中心添加 MiMo-V2.5-ASR 预设",
                code="engine_not_ready",
            )

    def close(self) -> None:
        """无本地资源需要释放（保持与本地引擎一致的接口约定）。"""
        return None

    # ── 对外接口 ────────────────────────────────────────────

    def transcribe_file(
        self,
        wav_path: str,
        high_precision: bool = True,
        *,
        cancel_event: Optional[threading.Event] = None,
        progress_cb=None,
        context_text: str = "",
    ) -> Iterator[TranscriptRecord]:
        """读取本地 WAV → 内存分片 → 逐片云端转写 → 全局时间轴逐句产出。

        Args:
            wav_path: 本地 WAV 绝对路径（16kHz/16bit/mono，extract_audio 产物）。
            high_precision: 兼容本地引擎接口签名，云端固定使用该模型。
            cancel_event: 协作式取消信号；每片调用前检查。
            progress_cb: 可选回调 ``callable(stage: str, ratio: float)``，
                离散阶段（encode/stream）按分片推进。
            context_text: 兼容接口签名；MiMo 不支持 Prompt 上下文，忽略。
        """
        path = Path(wav_path)
        size = path.stat().st_size if path.exists() else 0
        if size <= _WAV_HEADER_BYTES:
            raise CloudProviderError(f"待上传音频文件不存在或为空: {wav_path}")

        self._emit(progress_cb, "encode", _STAGE_ENCODE)
        pcm = _read_wav_pcm(path)
        total_sec = len(pcm) / _BYTES_PER_SECOND
        if total_sec <= 0:
            raise CloudProviderError("音频中没有可用 PCM 数据")

        chunks = _split_pcm(pcm)
        total = len(chunks)
        logger.info(f"[mimo-asr] 音频 {total_sec:.1f}s 切为 {total} 片（180s/片，重叠 1s）")

        prev_text = ""
        for idx, (start_sec, chunk_pcm) in enumerate(chunks):
            if cancel_event is not None and cancel_event.is_set():
                raise CloudProviderError("已取消", code="cancelled")
            # 离散进度：stream 阶段随分片序号线性推进
            ratio = _STAGE_STREAM_START + (idx / total) * (_STAGE_STREAM_END - _STAGE_STREAM_START)
            self._emit(progress_cb, "stream", ratio)

            data_uri = _pcm_data_uri(chunk_pcm)
            text = self._request_with_retry(
                data_uri, api_key=self.api_key, cancel_event=cancel_event
            )
            text = _strip_overlap(prev_text, text)
            # 去重前的原始文本尾部供下一片做重叠匹配（去重后的尾部可能已被裁剪）
            prev_text = text

            # 本片时间窗：起点 = 片序号 × 步长，终点 = 下一片起点（末片取音频总长），
            # 重叠的 1 秒音频归属上一片，保证全局时间轴严格单调衔接
            stride = _CHUNK_DURATION_SEC - _CHUNK_OVERLAP_SEC
            window_start = idx * stride
            if idx == total - 1:
                window_end = total_sec
            else:
                window_end = min(total_sec, window_start + stride)
            yield from _split_sentences_to_records(
                text, window_start, window_end, self.engine_name, start_index=idx
            )

        if cancel_event is not None and cancel_event.is_set():
            raise CloudProviderError("已取消", code="cancelled")

    # ── 云端调用 ────────────────────────────────────────────

    def _request_with_retry(
        self,
        data_uri: str,
        api_key: str,
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """有限退避重试；直播同时受请求预算限制，并重试网络及服务暂时错误。"""
        attempt = 0
        while True:
            check_budget(self)
            if cancel_event is not None and cancel_event.is_set():
                raise CloudProviderError("已取消", code="cancelled")
            try:
                text = self._request_once(data_uri, api_key)
                check_budget(self)
                return text
            except CloudProviderError as exc:
                if not can_retry(self, exc) or attempt >= _MAX_429_RETRIES:
                    raise
                delay = _RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(f"[mimo-asr] 暂时性错误，{delay:.0f}s 后重试（第 {attempt + 1} 次）")
                # 退避等待期间同样响应取消
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    check_budget(self)
                    if cancel_event is not None and cancel_event.is_set():
                        raise CloudProviderError("已取消", code="cancelled")
                    time.sleep(retry_sleep(self, deadline - time.monotonic()))
                attempt += 1

    def _request_once(self, data_uri: str, api_key: str) -> str:
        """单次同步调用 chat/completions，返回整片转写文本。"""
        import requests

        payload = {
            "model": self.model_id,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_audio", "input_audio": {"data": data_uri}}
                    ],
                }
            ],
            "asr_options": {"language": "zh"},
        }
        headers = {
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        }
        try:
            resp = requests.post(
                self.completions_url, headers=headers, json=payload, timeout=request_timeouts(self, _TIMEOUTS)
            )
        except requests.RequestException as exc:
            detail = str(exc).replace(api_key, "***") if api_key else str(exc)
            raise CloudProviderError(f"云端提交失败（网络异常）: {detail}", code="network_error") from exc

        if resp.status_code in (401, 403):
            raise CloudProviderError("MiMo API Key 无效或无权访问，请在配置中心核对计费方式、区域及对应 Key", code="authentication_failed")
        if resp.status_code == 402:
            raise CloudProviderError("MiMo 余额或套餐额度不足，请在配置中心核对当前计费方式；不会自动切换按量付费", code="quota_exhausted")
        if resp.status_code == 429:
            detail = _safe_error_detail(resp, api_key)
            try:
                error = resp.json().get("error", {})
                quota_hint = str(error.get("code", "")) + " " + detail if isinstance(error, dict) else detail
            except (ValueError, AttributeError):
                quota_hint = detail
            if any(marker in quota_hint.lower() for marker in (
                "insufficient_quota", "quota_exhausted", "credits_exhausted",
                "insufficient credits", "monthly quota", "额度耗尽", "套餐额度不足", "余额不足",
            )):
                raise CloudProviderError("MiMo 套餐额度已耗尽，请检查套餐用量；不会自动切换按量付费", code="quota_exhausted")
            raise CloudProviderError("MiMo 请求过于频繁或套餐额度不足（429），请检查用量或稍后重试", code="rate_limited")
        if resp.status_code != 200:
            raise CloudProviderError(
                f"云端提交失败（HTTP {resp.status_code}）: {_safe_error_detail(resp, api_key)}",
                code="provider_unavailable" if resp.status_code >= 500 else "cloud_provider_error"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise CloudProviderError("云端响应不是有效 JSON") from exc
        text = _extract_message_text(data)
        choices = data.get("choices", []) if isinstance(data, dict) else []
        valid_empty = bool(choices and isinstance(choices[0], dict)
                           and isinstance(choices[0].get("message"), dict)
                           and choices[0]["message"].get("content") in ("", []))
        if not text and not (getattr(self, "_live_deadline", None) is not None and valid_empty):
            raise CloudProviderError("云端未返回有效转写文本")
        return text

    @staticmethod
    def _emit(progress_cb, stage: str, ratio: float) -> None:
        if progress_cb is not None:
            try:
                progress_cb(stage, ratio)
            except Exception:
                logger.warning("mimo progress_cb 异常（忽略）", exc_info=True)


# ── WAV 读取与分片（共享实现见 services/asr/pcm_chunk.py）────


def _split_pcm(pcm: bytes) -> list[tuple[float, bytes]]:
    """按本引擎分片参数切片：180 秒/片、重叠 1 秒。"""
    return _split_pcm_shared(pcm, _CHUNK_DURATION_SEC, _CHUNK_OVERLAP_SEC)


# ── 文本拼接与时间轴 ───────────────────────────────────────


def _extract_message_text(data: dict) -> str:
    """从 chat/completions 响应提取文本，兼容 content 为字符串/块数组两种形态。"""
    try:
        choices = data.get("choices") or []
        first = choices[0] if choices else {}
        message = first.get("message") or {}
        content = message.get("content")
    except (AttributeError, IndexError, TypeError):
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(
            str(item.get("text") or "") for item in content if isinstance(item, dict)
        ).strip()
    return ""


class MimoLiveProvider(MimoAsrEngine):
    """mimo-v2.5-asr 直播监听 provider：分片级同步转写（粗转）。

    直播管线每 20 秒产出一个 WAV 分片，本 provider 逐片 Base64 直传
    MiMo 同步识别，句级时间在片内按字符占比均分（粗转可接受）。
    下播精转由本地引擎负责，``transcribe_file`` 不参与。
    """

    name = "mimo"
    live_request_budget = 60.0

    def transcribe_chunk(self, chunk) -> list:
        """转写一个直播分片，返回段内相对时间戳的句子列表。"""
        from services.asr.base import TranscriptSegment

        path = Path(chunk.path)
        size = path.stat().st_size if path.exists() else 0
        if size <= _WAV_HEADER_BYTES:
            return []
        # MiMo can return "0." for digital silence. Inspect the captured PCM,
        # not the returned text: even quiet speech saying zero must survive.
        if not any(_read_wav_pcm(path)):
            return []
        data_uri = "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
        self._live_deadline = time.monotonic() + self.live_request_budget
        text = self._request_with_retry(data_uri, api_key=self.api_key)
        duration = float(getattr(chunk, "duration", 0.0) or 0.0)
        return [
            TranscriptSegment(start=round(s, 3), end=round(e, 3), text=t, confidence=0.0)
            for s, e, t in _sentence_windows(text, 0.0, duration)
        ]

    def transcribe_file(self, wav_path: str, high_precision: bool = True, **_kwargs):
        """直播下播精转由本地引擎负责，云 provider 不参与。"""
        return iter([])


def _safe_error_detail(resp, api_key: str = "") -> str:
    """从错误响应提取脱敏后的提示文本，不回显凭证。"""
    text = ""
    try:
        data = resp.json()
    except ValueError:
        text = resp.text or ""
    else:
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            text = str(error.get("message") or "")
        if not text:
            message = data.get("message") or data.get("code") or "" if isinstance(data, dict) else ""
            text = message if isinstance(message, str) else ""
    if not text:
        return ""
    if api_key:
        text = text.replace(api_key, "***")
    return text[:200]

# coding: utf-8
"""qwen-audio-3.0-asr-flash 云端文件转写引擎（同步 HTTP，本地 Base64 直传，长音频自动分片）。

官方规格（platform.qianwenai.com）：
- 非实时、HTTP 同步调用；输入方式 URL / Base64，单次 1 个 → **本地音频无需公网托管**；
- 音频 ≤5 分钟 / 2GB；Base64 直传时编码后 ≤10MB（16kHz/16bit/mono WAV 约 3.9 分钟）；
- 不支持说话人分离、情感识别；支持热词、Prompt 上下文。

长音频自动分片（与 ``MimoAsrEngine`` 同一模式，共享 ``services/asr/pcm_chunk.py``）：
超过单片上限的音频在内存中切成 225 秒/片（相邻片重叠 1 秒），逐片串行调用后
按全局时间轴拼接，用户提交任意时长音频即可转写（入口层设 2 小时成本保护上限）。

调用：``POST /api/v1/services/aigc/multimodal-generation/generation``，
``input.messages[0].content`` 携带 ``input_audio.data``（data URI），SSE 流式返回。

- 进度：离散阶段（编码 → 流式接收 → 解析），不伪造精确百分比；分片路径按片序号推进；
- 取消：同步请求采用 SSE 流式读取，每行检查取消信号，中断即止（无云端残留订单）；
  分片路径每片调用前额外检查；
- 限流：单片 429 指数退避重试最多 2 次；
- 安全：日志不输出 API Key / data URI 内容；错误消息对凭证脱敏。
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

from services.asr.pcm_chunk import (
    BYTES_PER_SECOND,
    WAV_HEADER_BYTES,
    build_wav,
    pcm_data_uri,
    read_wav_pcm,
    sentence_windows,
    split_pcm,
    split_sentences_to_records,
    strip_overlap,
)
from services.asr.qwen_api_key import get_qwen_api_key
from services.transcribe.models import CloudProviderError, TranscriptRecord
from .live_budget import can_retry, check_budget, request_timeouts, retry_sleep

logger = logging.getLogger(__name__)

# DashScope 多模态生成（同步）端点
_GENERATION_URL = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
_MODEL = "qwen-audio-3.0-asr-flash"

# 官方上限（单片）
_MAX_DURATION_SEC = 5 * 60  # 5 分钟
_MAX_BASE64_BYTES = 10 * 1024 * 1024  # Base64 直传编码后 ≤10MB

# ── 分片参数（长音频自动分片）────────────────────────────────
_CHUNK_DURATION_SEC = 225
"""每片时长（秒）：225s × 32KB/s = 7.2MB，Base64 后 9.6MB < 10MB 上限，
且低于官方 5 分钟时长上限（留约 8% 余量）。"""
_CHUNK_OVERLAP_SEC = 1
"""相邻片重叠（秒）：避免句子被拦腰切断丢字，重叠文本做去重。"""

# 429 退避重试：基数（秒）与最大次数
_RETRY_BASE_DELAY = 2.0
_MAX_429_RETRIES = 2

# 请求超时（秒）：(connect, read)
_TIMEOUTS = (10, 600)
# 直播分片（≈20 秒 WAV，Base64 后 <1MB）同步调用超时：(connect, read)
_LIVE_TIMEOUTS = (10, 60)

# 离散进度阶段（总进度区间 0.25~0.90 内）
_STAGE_RATIOS = {"encode": 0.30, "stream": 0.45, "parse": 0.85}
# 分片路径：stream 阶段随片序号线性推进，末段 parse 封顶 0.90
_CHUNK_STREAM_START = 0.35
_CHUNK_STREAM_END = 0.90


class QwenAudioFlashEngine:
    """qwen-audio-3.0-asr-flash 本地 Base64 直传转写引擎。"""

    # 引擎短标识（engine_factory 与任务元数据使用）
    engine_name = "qwen_audio_flash"

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_id: str = _MODEL,
        base_url: str = "",
    ):
        self.api_key = (api_key or "").strip() or get_qwen_api_key()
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
        if base:
            if base.endswith("/api/v1/services/aigc/multimodal-generation/generation"):
                # 用户直接填写了完整生成端点
                self.generation_url = base
            else:
                # 兼容两种常见填法：纯域名（dashscope.aliyuncs.com）或
                # 以 /api/v1 结尾的标准 API 根（先剥掉再拼，避免 /api/v1 重复）
                if base.endswith("/api/v1"):
                    base = base[: -len("/api/v1")]
                self.generation_url = base + "/api/v1/services/aigc/multimodal-generation/generation"
        else:
            self.generation_url = _GENERATION_URL
        if not self.api_key:
            raise CloudProviderError(
                "qwen-audio API Key 未配置，请先在转写页填写并确认",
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
        """读取本地 WAV → Base64 直传云端同步转写，逐句产出 TranscriptRecord。

        超过单次直传上限的音频自动分片：内存中按 225 秒/片（重叠 1 秒）切分，
        逐片串行调用云端，重叠文本去重后按全局时间轴拼接；短音频保持单片直传。

        Args:
            wav_path: 本地 WAV 绝对路径（16kHz/16bit/mono，extract_audio 产物）。
            high_precision: 兼容本地引擎接口签名，云端固定使用该模型。
            cancel_event: 协作式取消信号；SSE 流式读取时逐行检查，
                分片路径每片调用前额外检查。
            progress_cb: 可选回调 ``callable(stage: str, ratio: float)``，
                在离散阶段（encode/stream/parse）切换时调用；分片路径按片序号推进。
            context_text: 上下文增强内容（热词/领域描述）；非空时作为
                ``input_text`` 消息插入到音频消息之前（官方 Prompt 上下文用法），
                分片后每片请求均携带。
        """
        path = Path(wav_path)
        size = path.stat().st_size if path.exists() else 0
        if size <= 0:
            raise CloudProviderError(f"待上传音频文件不存在或为空: {wav_path}")

        self._emit(progress_cb, "encode", _STAGE_RATIOS["encode"])
        pcm = read_wav_pcm(path)
        total_sec = len(pcm) / BYTES_PER_SECOND
        if total_sec <= 0:
            raise CloudProviderError("音频中没有可用 PCM 数据")

        # 短音频（单片直传同时满足时长与 Base64 上限）：保持原直传路径
        if total_sec <= _CHUNK_DURATION_SEC and size * 4 / 3 <= _MAX_BASE64_BYTES:
            text = self._request(
                _wav_data_uri(path),
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                context_text=context_text,
            )
            self._emit(progress_cb, "parse", _STAGE_RATIOS["parse"])
            yield from split_sentences_to_records(text, 0.0, total_sec, self.engine_name)
            return

        # 长音频：自动分片（225 秒/片，重叠 1 秒）→ 逐片转写 → 全局时间轴拼接
        chunks = split_pcm(pcm, _CHUNK_DURATION_SEC, _CHUNK_OVERLAP_SEC)
        total = len(chunks)
        stride = _CHUNK_DURATION_SEC - _CHUNK_OVERLAP_SEC
        logger.info(
            f"[qwen-audio] 音频 {total_sec:.1f}s 切为 {total} 片"
            f"（{_CHUNK_DURATION_SEC}s/片，重叠 {_CHUNK_OVERLAP_SEC}s）"
        )

        prev_text = ""
        for idx, (_start_sec, chunk_pcm) in enumerate(chunks):
            if cancel_event is not None and cancel_event.is_set():
                raise CloudProviderError("已取消", code="cancelled")
            # 离散进度：stream 阶段随分片序号线性推进
            ratio = _CHUNK_STREAM_START + (idx / total) * (_CHUNK_STREAM_END - _CHUNK_STREAM_START)
            self._emit(progress_cb, "stream", ratio)

            text = self._request_with_retry(
                pcm_data_uri(chunk_pcm),
                cancel_event=cancel_event,
                context_text=context_text,
            )
            text = strip_overlap(prev_text, text)
            # 去重前的原始文本尾部供下一片做重叠匹配（去重后的尾部可能已被裁剪）
            prev_text = text

            # 本片时间窗：起点 = 片序号 × 步长，终点 = 下一片起点（末片取音频总长），
            # 重叠的 1 秒音频归属上一片，保证全局时间轴严格单调衔接
            window_start = idx * stride
            if idx == total - 1:
                window_end = total_sec
            else:
                window_end = min(total_sec, window_start + stride)
            yield from split_sentences_to_records(
                text, window_start, window_end, self.engine_name, start_index=idx
            )

        self._emit(progress_cb, "parse", _CHUNK_STREAM_END)
        if cancel_event is not None and cancel_event.is_set():
            raise CloudProviderError("已取消", code="cancelled")

    # ── 云端调用 ────────────────────────────────────────────

    def _request_with_retry(
        self,
        data_uri: str,
        *,
        cancel_event: Optional[threading.Event] = None,
        context_text: str = "",
    ) -> str:
        """有限退避重试；直播同时受请求预算限制，并重试网络及服务暂时错误。"""
        attempt = 0
        while True:
            check_budget(self)
            if cancel_event is not None and cancel_event.is_set():
                raise CloudProviderError("已取消", code="cancelled")
            try:
                text = self._request(
                    data_uri, cancel_event=cancel_event, context_text=context_text
                )
                check_budget(self)
                return text
            except CloudProviderError as exc:
                if not can_retry(self, exc) or attempt >= _MAX_429_RETRIES:
                    raise
                delay = _RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(f"[qwen-audio] 暂时性错误，{delay:.0f}s 后重试（第 {attempt + 1} 次）")
                # 退避等待期间同样响应取消
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    check_budget(self)
                    if cancel_event is not None and cancel_event.is_set():
                        raise CloudProviderError("已取消", code="cancelled")
                    time.sleep(retry_sleep(self, deadline - time.monotonic()))
                attempt += 1

    def _request(
        self,
        data_uri: str,
        *,
        cancel_event: Optional[threading.Event] = None,
        progress_cb=None,
        context_text: str = "",
    ) -> str:
        """SSE 流式提交音频并收集转写文本；取消时中断请求。"""
        import requests

        if cancel_event is not None and cancel_event.is_set():
            raise CloudProviderError("已取消", code="cloud_order_may_continue")

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "input_audio", "input_audio": {"data": data_uri}}
                ],
            }
        ]
        # 上下文增强：input_text 消息必须成对出现在音频消息之前（官方 Prompt 上下文用法）
        context = (context_text or "").strip()
        if context:
            messages.insert(
                0,
                {
                    "role": "user",
                    "content": [{"type": "input_text", "input_text": context}],
                },
            )
        payload = {
            "model": self.model_id,
            "input": {"messages": messages},
            "parameters": {"format": "wav"},
        }
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "X-DashScope-SSE": "enable",
        }
        try:
            resp = requests.post(
                self.generation_url,
                headers=headers,
                json=payload,
                timeout=_TIMEOUTS,
                stream=True,
            )
        except requests.RequestException as exc:
            # 大音频流式上传被云端"提前拒绝"（Key 失效/路径错误/模型不支持）时，
            # 连接会在上传中途被掐断，本地只能看到 SSL/连接中断。
            # 用最小请求探测真实原因，给出可操作的错误信息。
            hint = self._probe_api_status()
            if hint:
                raise CloudProviderError(f"{hint}（原始异常: {type(exc).__name__}）") from exc
            raise CloudProviderError(f"云端提交失败（网络异常）: {exc}") from exc

        if resp.status_code == 401:
            raise CloudProviderError("API Key 无效或已过期，请在转写页重新填写并确认")
        if resp.status_code == 429:
            # rate_limited 码供 _request_with_retry 识别并指数退避重试
            raise CloudProviderError("请求过于频繁或额度不足（429），请稍后再试", code="rate_limited")
        if resp.status_code != 200:
            raise CloudProviderError(
                f"云端提交失败（HTTP {resp.status_code}）: {_safe_error_detail(resp, self.api_key)}"
            )

        # SSE 逐行解析：data: {...}，[DONE] 结束；每行检查取消并推进进度
        text_parts: list[str] = []
        line_count = 0
        try:
            for raw_line in resp.iter_lines(decode_unicode=True):
                if cancel_event is not None and cancel_event.is_set():
                    resp.close()
                    raise CloudProviderError("已取消", code="cloud_order_may_continue")
                line = (raw_line or "").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                except ValueError:
                    continue  # 忽略畸形行，不中断整体解析
                chunk = _extract_delta_text(event)
                if chunk:
                    text_parts.append(chunk)
                line_count += 1
                if progress_cb is not None:
                    # 流式接收阶段：0.45 → 0.85 随行数缓慢递增（封顶）
                    ratio = min(
                        _STAGE_RATIOS["parse"] - 0.01,
                        _STAGE_RATIOS["stream"] + (line_count / 400.0) * 0.39,
                    )
                    self._emit(progress_cb, "stream", ratio)
        except requests.RequestException as exc:
            raise CloudProviderError(f"云端响应中断（网络异常）: {exc}") from exc
        finally:
            resp.close()

        if cancel_event is not None and cancel_event.is_set():
            raise CloudProviderError("已取消", code="cloud_order_may_continue")

        text = "".join(text_parts).strip()
        if not text:
            # 无增量文本：尝试非流式 fallback 字段（部分实现直接返回完整内容）
            raise CloudProviderError("云端未返回有效转写文本")
        return text

    def _probe_api_status(self) -> Optional[str]:
        """网络异常后的最小请求探测：暴露被大请求体掩盖的真实拒绝原因。

        用一段 0.2 秒静音 WAV（约 8KB）重新提交同样的 URL/Key/模型：
        - 请求体极小时云端会正常返回 HTTP 状态码而不是掐断连接；
        - 探测成功（200）说明链路正常，原异常是瞬时网络抖动，返回 None；
        - 探测也失败则保持原网络异常结论，返回 None。
        """
        import requests

        probe_audio = pcm_data_uri(build_wav(b"\x00" * int(0.2 * BYTES_PER_SECOND)))
        payload = {
            "model": self.model_id,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_audio", "input_audio": {"data": probe_audio}}
                        ],
                    }
                ]
            },
            "parameters": {"format": "wav"},
        }
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "X-DashScope-SSE": "enable",
        }
        try:
            resp = requests.post(
                self.generation_url, headers=headers, json=payload, timeout=(5, 30)
            )
        except requests.RequestException:
            return None  # 探测同样失败：链路确实不通，维持原网络异常结论
        if resp.status_code == 200:
            return None  # 链路正常：原异常为瞬时网络抖动
        if resp.status_code == 401:
            return "探测确认：API Key 无效或已过期，请在转写页/配置中心重新填写并确认"
        if resp.status_code == 404:
            return (
                f"探测确认：API 地址不存在（404），请检查配置的 Base URL 是否正确"
                f"（当前: {self.generation_url}）"
            )
        if resp.status_code in (400, 422):
            detail = _safe_error_detail(resp, self.api_key)
            return (
                f"探测确认：请求被云端拒绝（HTTP {resp.status_code}），"
                f"请检查模型名称等配置是否正确。{detail}"
            )
        if resp.status_code == 429:
            return "探测确认：请求过于频繁或额度不足（429），请稍后再试"
        return None

    @staticmethod
    def _emit(progress_cb, stage: str, ratio: float) -> None:
        if progress_cb is not None:
            try:
                progress_cb(stage, ratio)
            except Exception:
                logger.warning("qwen progress_cb 异常（忽略）", exc_info=True)


def _wav_data_uri(wav_path: Path) -> str:
    """读取 WAV 并构造 data URI（audio/wav;base64,...）。"""
    raw = wav_path.read_bytes()
    encoded = base64.b64encode(raw).decode("ascii")
    return "data:audio/wav;base64," + encoded


def _extract_delta_text(event: dict) -> str:
    """从 SSE 事件中提取增量文本，兼容 choices[].delta 与 message 结构。"""
    output = event.get("output") or event
    choices = output.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        delta = first.get("delta")
        if isinstance(delta, dict) and delta.get("content") is not None:
            content = delta["content"]
        else:
            message = first.get("message")
            content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(item.get("text") or "")
                for item in content
                if isinstance(item, dict)
            )
    return ""


def _split_sentences(text: str, engine_name: str) -> Iterator[TranscriptRecord]:
    """将整段转写文本按标点/换行粗切为句子，时间按字符占比均分。

    同步 flash 模型不返回句子时间戳，此切分仅为导出文稿提供可用的
    时间轴（SRT/CSV），不宣称精确时间。
    """
    # 按句末标点或换行切分，保留标点
    import re

    parts = [p for p in re.split(r"(?<=[。！？!?；;\n])", text) if p and p.strip()]
    total_len = sum(len(p) for p in parts) or 1
    cursor = 0.0
    # 总时长未知时按每字符 0.1 秒估算，保证时间单调
    end_sec = _estimate_duration_sec(text)
    index = 0
    for part in parts:
        index += 1
        ratio = len(part) / total_len
        start = cursor
        cursor = min(end_sec, cursor + end_sec * ratio)
        yield TranscriptRecord(
            index=index,
            start_sec=round(start, 3),
            end_sec=round(cursor, 3),
            text=part.strip(),
            engine=engine_name,
            confidence_raw=None,
            confidence_type="unknown",
            segment_index=0,
        )


def _estimate_duration_sec(text: str) -> float:
    """无真实时长时按字符估算（汉语约 4 字/秒，外语按字符折算）。"""
    length = len(text)
    if length <= 0:
        return 0.1
    return max(1.0, length / 4.0)


def _safe_error_detail(resp, api_key: str = "") -> str:
    """从错误响应提取脱敏后的提示文本，不回显凭证（V2 §16.4）。"""
    text = ""
    try:
        data = resp.json()
    except ValueError:
        text = resp.text or ""
    else:
        message = data.get("message") or data.get("code") or ""
        text = message if isinstance(message, str) else ""
    if not text:
        return ""
    if api_key:
        text = text.replace(api_key, "***")
    return text[:200]


class QwenLiveProvider(QwenAudioFlashEngine):
    """qwen-audio-3.0-asr-flash 直播监听 provider：分片级同步转写（粗转）。

    直播管线每 20 秒产出一个 WAV 分片（约 640KB，Base64 后不足 1MB，远低于
    单次直传上限），本 provider 逐片 Base64 直传 DashScope **非流式**同步接口，
    一次响应、无 SSE 增量拼接歧义；句级时间在片内按字符占比均分（粗转可接受）。
    下播精转由本地引擎负责，``transcribe_file`` 不参与。
    """

    name = "qwen"
    live_request_budget = 60.0

    def transcribe_chunk(self, chunk) -> list:
        """转写一个直播分片，返回段内相对时间戳的句子列表。"""
        from services.asr.base import TranscriptSegment

        path = Path(chunk.path)
        size = path.stat().st_size if path.exists() else 0
        if size <= WAV_HEADER_BYTES:
            return []
        self._live_deadline = time.monotonic() + self.live_request_budget
        text = self._request_with_retry(_wav_data_uri(path))
        duration = float(getattr(chunk, "duration", 0.0) or 0.0)
        return [
            TranscriptSegment(start=round(s, 3), end=round(e, 3), text=t, confidence=0.0)
            for s, e, t in sentence_windows(text, 0.0, duration)
        ]

    def transcribe_file(self, wav_path: str, high_precision: bool = True, **_kwargs):
        """直播下播精转由本地引擎负责，云 provider 不参与。"""
        return iter([])

    def _request(
        self,
        data_uri: str,
        *,
        cancel_event: Optional[threading.Event] = None,
        progress_cb=None,
        context_text: str = "",
    ) -> str:
        """直播分片：非流式同步调用，返回整片文本（覆盖父类 SSE 实现，复用其 429 退避）。"""
        import requests

        payload = {
            "model": self.model_id,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_audio", "input_audio": {"data": data_uri}}
                        ],
                    }
                ]
            },
            "parameters": {"format": "wav"},
        }
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
        }
        try:
            resp = requests.post(
                self.generation_url, headers=headers, json=payload, timeout=request_timeouts(self, _LIVE_TIMEOUTS)
            )
        except requests.RequestException as exc:
            detail = str(exc).replace(self.api_key, "***") if self.api_key else str(exc)
            raise CloudProviderError(f"云端提交失败（网络异常）: {detail}", code="network_error") from exc

        if resp.status_code in (401, 403):
            raise CloudProviderError("API Key 无效或无权访问，请在配置中心更新 DashScope API Key", code="authentication_failed")
        if resp.status_code == 429:
            raise CloudProviderError("请求过于频繁或额度不足（429）", code="rate_limited")
        if resp.status_code != 200:
            raise CloudProviderError(
                f"云端提交失败（HTTP {resp.status_code}）: {_safe_error_detail(resp, self.api_key)}",
                code="provider_unavailable" if resp.status_code >= 500 else "cloud_provider_error"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise CloudProviderError("云端响应不是有效 JSON") from exc
        text = _extract_delta_text(data).strip()
        output = data.get("output", {}) if isinstance(data, dict) else {}
        choices = output.get("choices", []) if isinstance(output, dict) else []
        content = choices[0].get("message", {}).get("content") if choices and isinstance(choices[0], dict) else None
        valid_empty = content == "" or content == [] or (isinstance(content, list) and content
                      and all(isinstance(item, dict) and item.get("text") == "" for item in content))
        if not text and not valid_empty:
            raise CloudProviderError("云端未返回有效转写文本")
        return text


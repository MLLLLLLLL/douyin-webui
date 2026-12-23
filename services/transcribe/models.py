# coding: utf-8
"""音频转写（离线媒体转写）—— 数据模型与异常定义（契约层）。

本模块是 ``services/transcribe`` 的公共契约：状态枚举、任务数据结构、
转写记录结构与异常类型均由本模块定义，供 store / runner / exporters /
web_server 路由共同引用，保证接口一致。
"""

from __future__ import annotations

import re
from dataclasses import MISSING, dataclass, field, fields as dc_fields
from enum import Enum
from pathlib import Path
from typing import Optional


# ── 任务状态 ────────────────────────────────────────────────


class TaskStatus(str, Enum):
    """离线转写任务状态机（与 V2 文档 §5.1 一致）。"""

    PENDING = "pending"
    EXTRACTING = "extracting"
    TRANSCRIBING = "transcribing"
    EXPORTING = "exporting"
    CANCELLING = "cancelling"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATUSES = frozenset(
    {
        TaskStatus.DONE,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.INTERRUPTED,
    }
)

# 状态机合法流转表（V2 §5.2）
_ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset(
        {
            TaskStatus.EXTRACTING,
            TaskStatus.CANCELLING,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        }
    ),
    TaskStatus.EXTRACTING: frozenset(
        {
            TaskStatus.TRANSCRIBING,
            TaskStatus.CANCELLING,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        }
    ),
    TaskStatus.TRANSCRIBING: frozenset(
        {
            TaskStatus.EXPORTING,
            TaskStatus.CANCELLING,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        }
    ),
    TaskStatus.EXPORTING: frozenset(
        {
            TaskStatus.DONE,
            TaskStatus.CANCELLING,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        }
    ),
    TaskStatus.CANCELLING: frozenset({TaskStatus.CANCELLED}),
}

# 运行时非终态（进程重启后统一标记为 interrupted）
_RUNNING_STATUSES = frozenset(
    {
        TaskStatus.PENDING,
        TaskStatus.EXTRACTING,
        TaskStatus.TRANSCRIBING,
        TaskStatus.EXPORTING,
        TaskStatus.CANCELLING,
    }
)


def is_terminal(status: str | TaskStatus) -> bool:
    return TaskStatus(status) in TERMINAL_STATUSES


def can_transition(from_status: str | TaskStatus, to_status: str | TaskStatus) -> bool:
    """校验状态流转是否合法；未知状态抛 ``TranscribeError``（API 层可映射 409）。"""
    try:
        src = TaskStatus(from_status)
        dst = TaskStatus(to_status)
    except ValueError as e:
        raise TranscribeError(f"未知任务状态: {e}") from e
    return dst in _ALLOWED_TRANSITIONS.get(src, frozenset())


# ── 转写记录 ────────────────────────────────────────────────


@dataclass
class TranscriptRecord:
    """一条转写记录（V2 §6.3）。

    - ``start_sec`` / ``end_sec`` 始终是相对完整媒体起点的秒数；
    - ``confidence_raw`` 允许为 None（引擎无句级分数）；
    - ``confidence_type`` 用于标识原始分数的语义，避免跨引擎误比较。
    """

    index: int
    start_sec: float
    end_sec: float
    text: str
    engine: str = ""
    confidence_raw: Optional[float] = None
    confidence_type: str = "unknown"  # avg_logprob | probability | provider_score | unknown
    segment_index: int = 0

    @property
    def start(self) -> float:
        """与 ``TranscriptSegment`` 接口对齐（runner 统一按 ``seg.start`` 读取）。"""
        return self.start_sec

    @property
    def end(self) -> float:
        return self.end_sec

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "start_sec": self.start_sec,
            "end_sec": self.end_sec,
            "text": self.text,
            "engine": self.engine,
            "confidence_raw": self.confidence_raw,
            "confidence_type": self.confidence_type,
            "segment_index": self.segment_index,
        }


# ── 任务元数据 ──────────────────────────────────────────────


@dataclass
class TranscribeTask:
    """一个离线转写任务的持久化元数据（V2 §6.2）。"""

    task_id: str
    status: str = TaskStatus.PENDING.value
    action: str = "transcribe"
    """任务动作：``transcribe``（识别转写）| ``extract_only``（仅分离音频，不识别）。"""
    progress: float = 0.0
    stage_progress: float = 0.0
    source: dict = field(default_factory=dict)
    resolved_path: str = ""
    extractor: str = "local"
    requested_engine: str = "auto"
    resolved_engine: str = ""
    api_profile_id: str = ""
    api_model_id: str = ""
    api_profile_name: str = ""
    api_model_display_name: str = ""
    whisper_model: Optional[str] = None
    context_enhance: bool = False
    """是否启用上下文增强（Prompt 上下文：热词/领域描述提升专有名词准确率，qwen 云引擎）。"""
    context_text: str = ""
    """上下文内容（input_text 消息），仅 qwen_audio_flash 引擎使用。"""
    media_duration_sec: Optional[float] = None
    media_size_bytes: Optional[int] = None
    audio_size_bytes: Optional[int] = None
    records_count: int = 0
    retain_audio: bool = False
    created_at: str = ""
    updated_at: str = ""
    finished_at: Optional[str] = None
    error: Optional[dict] = None  # {"code": ..., "message": ...}
    exports: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = self.__dict__.copy()
        data["status"] = TaskStatus(self.status).value
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "TranscribeTask":
        """从 ``tasks.json`` 单项构造任务。

        - 非法 ``status`` 立即抛 ``ValueError``（store.load 的 per-item 兜底会跳过该
          损坏项），避免 ``to_dict`` / ``is_terminal`` 运行期再抛错导致
          ``recover_on_startup`` 崩溃；
        - 缺键字段回退 dataclass 默认值（区分 ``default`` 与 ``default_factory``），
          避免 ``None`` 覆盖默认值（如 ``exports=None`` 进 JSON 破坏下游契约）。
        """
        status = data.get("status", TaskStatus.PENDING.value)
        try:
            TaskStatus(status)
        except ValueError:
            raise ValueError(f"未知任务状态: {status!r}") from None
        kwargs: dict = {}
        for f in dc_fields(cls):
            if f.name in data:
                kwargs[f.name] = data[f.name]
            elif f.default is not MISSING:
                kwargs[f.name] = f.default
            elif f.default_factory is not MISSING:
                kwargs[f.name] = f.default_factory()
            else:
                kwargs[f.name] = None
        return cls(**kwargs)


# ── 异常 ────────────────────────────────────────────────────


class TranscribeError(Exception):
    """转写功能统一异常基类，携带稳定错误码。"""

    code: str = "transcribe_error"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class InvalidMediaError(TranscribeError):
    code = "invalid_media"


class NoAudioStreamError(InvalidMediaError):
    """媒体有效但没有音频流，可由采集工作流作为可预期跳过处理。"""


class SourceNotFoundError(TranscribeError):
    code = "source_not_found"


class EngineNotReadyError(TranscribeError):
    code = "engine_not_ready"


class ExtractorNotReadyError(TranscribeError):
    code = "extractor_not_ready"


class InsufficientStorageError(TranscribeError):
    code = "insufficient_storage"


class TaskNotTerminalError(TranscribeError):
    code = "task_not_terminal"


class InvalidStateTransitionError(TranscribeError):
    code = "invalid_state_transition"


class CloudProviderError(TranscribeError):
    code = "cloud_provider_error"


# ── 目录规划 ────────────────────────────────────────────────


_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def is_safe_task_id(task_id: str) -> bool:
    """任务 ID 安全名校验：只允许字母/数字/点/下划线/连字符。

    拒绝空值、绝对路径、``..`` 穿越、路径分隔符，以及 Windows 盘符相对路径
    （``C:foo``：``Path.is_absolute()`` 为假，但拼接后会跳出根目录）。
    """
    if not isinstance(task_id, str):
        return False
    return bool(_SAFE_TASK_ID_RE.fullmatch(task_id)) and task_id not in {".", ".."}


def safe_task_dir(root: Path, task_id: str) -> Path:
    """按 ``root / task_id`` 拼接任务目录；task_id 非法时抛 ``TranscribeError``。

    统一入口：校验后再拼路径，杜绝被篡改的 task_id 越出工作根目录（路径穿越）。
    """
    if not is_safe_task_id(task_id):
        raise TranscribeError(f"非法任务 ID: {task_id!r}", code="invalid_task_id")
    return Path(root) / task_id


def transcribe_root() -> Path:
    """转写功能数据根目录：``<runtime_root>/datas/transcribe``。"""
    from utils.app_paths import get_runtime_root

    return get_runtime_root() / "datas" / "transcribe"


def task_dir(task_id: str) -> Path:
    """某个任务的工作目录（task_id 非法时抛 ``TranscribeError``，防目录穿越）。"""
    return safe_task_dir(transcribe_root(), task_id)

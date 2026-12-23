"""Persistent models for collect-and-transcribe workflows.

The workflow is intentionally separate from :class:`TranscribeTask`: one
workflow owns collection state and a manifest, while the existing task store
continues to own extraction/ASR/export state for a single media file.
"""

from __future__ import annotations

import re
from dataclasses import MISSING, dataclass, field, fields as dc_fields
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from .media_tools import _sanitize_error_text


class WorkflowStatus(str, Enum):
    PENDING = "pending"
    COLLECTING = "collecting"
    DOWNLOADING = "downloading"
    DISPATCHING = "dispatching"
    PROCESSING = "processing"
    CANCELLING = "cancelling"
    DONE = "done"
    PARTIAL_FAILED = "partial_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


WORKFLOW_TERMINAL_STATUSES = frozenset(
    {
        WorkflowStatus.DONE,
        WorkflowStatus.PARTIAL_FAILED,
        WorkflowStatus.FAILED,
        WorkflowStatus.CANCELLED,
    }
)

WORKFLOW_ACTIVE_STATUSES = frozenset(
    {
        WorkflowStatus.PENDING,
        WorkflowStatus.COLLECTING,
        WorkflowStatus.DOWNLOADING,
        WorkflowStatus.DISPATCHING,
        WorkflowStatus.PROCESSING,
        WorkflowStatus.CANCELLING,
    }
)


class ManifestItemStatus(str, Enum):
    DISCOVERED = "discovered"
    DOWNLOADING = "downloading"
    DOWNLOADED = "downloaded"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"


MEDIA_SUFFIXES = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"})


_SAFE_WORKFLOW_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def is_safe_workflow_id(workflow_id: str) -> bool:
    """Return whether *workflow_id* is safe to use as a directory name."""
    if not isinstance(workflow_id, str):
        return False
    return bool(_SAFE_WORKFLOW_ID_RE.fullmatch(workflow_id)) and workflow_id not in {".", ".."}


def is_workflow_terminal(status: str | WorkflowStatus) -> bool:
    return WorkflowStatus(status) in WORKFLOW_TERMINAL_STATUSES


@dataclass
class WorkflowManifestItem:
    """A persisted collection result.

    ``relative_path`` is always relative to the workflow download directory.
    No caller should place an absolute path in API responses; the store keeps
    this item only as internal workflow metadata.
    """

    item_id: str
    aweme_id: str = ""
    title: str = ""
    source_url: str = ""
    status: str = ManifestItemStatus.DISCOVERED.value
    relative_path: str = ""
    size_bytes: Optional[int] = None
    duration_sec: Optional[float] = None
    error_code: str = ""
    error_message: str = ""
    child_task_id: str = ""
    child_status: str = ""
    retry_count: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowManifestItem":
        kwargs: dict[str, Any] = {}
        for spec in dc_fields(cls):
            if spec.name in data:
                kwargs[spec.name] = data[spec.name]
            elif spec.default is not MISSING:
                kwargs[spec.name] = spec.default
            elif spec.default_factory is not MISSING:
                kwargs[spec.name] = spec.default_factory()
        item = cls(**kwargs)
        ManifestItemStatus(item.status)
        return item

    def public_dict(self) -> dict[str, Any]:
        """A display-safe representation; deliberately omits filesystem paths."""
        result = self.to_dict()
        result.pop("relative_path", None)
        if result.get("error_message"):
            result["error_message"] = _sanitize_error_text(str(result["error_message"]))
        return result


@dataclass
class CollectionItem:
    """An adapter result before it is converted to a manifest item."""

    item_id: str
    aweme_id: str = ""
    title: str = ""
    source_url: str = ""
    status: str = ManifestItemStatus.DISCOVERED.value
    media_path: str = ""
    size_bytes: Optional[int] = None
    duration_sec: Optional[float] = None
    error_code: str = ""
    error_message: str = ""

    def to_manifest_item(self, download_dir: Path) -> WorkflowManifestItem:
        relative_path = ""
        if self.media_path:
            try:
                relative_path = str(Path(self.media_path).resolve().relative_to(download_dir.resolve()))
            except (OSError, ValueError):
                # The runner turns an external path into a failed item rather
                # than trusting an adapter that wrote outside its workflow root.
                return WorkflowManifestItem(
                    item_id=self.item_id,
                    aweme_id=self.aweme_id,
                    title=self.title,
                    source_url=self.source_url,
                    status=ManifestItemStatus.FAILED.value,
                    error_code="media_outside_download_dir",
                    error_message="media file is outside the workflow download directory",
                )
        return WorkflowManifestItem(
            item_id=self.item_id,
            aweme_id=self.aweme_id,
            title=self.title,
            source_url=self.source_url,
            status=self.status,
            relative_path=relative_path,
            size_bytes=self.size_bytes,
            duration_sec=self.duration_sec,
            error_code=self.error_code,
            error_message=self.error_message,
        )


@dataclass
class CollectionResult:
    items: list[CollectionItem] = field(default_factory=list)
    discovered_count: int = 0
    cancelled: bool = False
    error_code: str = ""
    error_message: str = ""


@dataclass
class TranscribeWorkflow:
    """Parent workflow persisted in ``workflows.json``.

    Fields are intentionally flat so the web API can pass a validated request
    into this model without a second untyped snapshot object.  ``download_dir``
    is internal-only and must be removed by :meth:`public_dict`.
    """

    workflow_id: str
    source_type: str
    source_url: str
    download_dir: str
    status: str = WorkflowStatus.PENDING.value
    max_videos: int = 20
    video_quality: str = "auto"
    failure_policy: str = "continue"
    retain_audio: bool = False
    # 云模型批量保护：0/None 表示不额外限制。费用以创建时快照中的
    # ``estimated_cost_per_minute`` 计算，避免运行中读取变化的配置。
    max_cloud_files: int = 0
    max_estimated_cost: Optional[float] = None
    estimated_cloud_cost: float = 0.0
    requested_engine: str = "auto"
    api_profile_id: str = ""
    api_model_id: str = ""
    api_profile_name: str = ""
    api_model_display_name: str = ""
    whisper_model: Optional[str] = None
    model_snapshot: dict[str, Any] = field(default_factory=dict)
    progress: float = 0.0
    current_stage: str = "pending"
    discovered_count: int = 0
    downloaded_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    child_done_count: int = 0
    child_failed_count: int = 0
    child_cancelled_count: int = 0
    manifest_version: int = 1
    checkpoint: dict[str, Any] = field(default_factory=dict)
    error: Optional[dict[str, str]] = None
    cancel_requested: bool = False
    created_at: str = ""
    updated_at: str = ""
    finished_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        result = self.__dict__.copy()
        result["status"] = WorkflowStatus(self.status).value
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TranscribeWorkflow":
        kwargs: dict[str, Any] = {}
        for spec in dc_fields(cls):
            if spec.name in data:
                kwargs[spec.name] = data[spec.name]
            elif spec.default is not MISSING:
                kwargs[spec.name] = spec.default
            elif spec.default_factory is not MISSING:
                kwargs[spec.name] = spec.default_factory()
        workflow = cls(**kwargs)
        if not is_safe_workflow_id(workflow.workflow_id):
            raise ValueError("unsafe workflow id")
        WorkflowStatus(workflow.status)
        return workflow

    def public_dict(self) -> dict[str, Any]:
        result = self.to_dict()
        download_dir = Path(self.download_dir) if self.download_dir else None
        result.pop("download_dir", None)
        if isinstance(result.get("error"), dict) and result["error"].get("message"):
            result["error"] = dict(result["error"])
            result["error"]["message"] = _sanitize_error_text(str(result["error"]["message"]))
        result["source"] = {"type": self.source_type, "url": self.source_url}
        result["stats"] = {
            "discovered": self.discovered_count,
            "downloaded": self.downloaded_count,
            "skipped": self.skipped_count,
            "failed": self.failed_count,
            "done": self.child_done_count,
            "child_failed": self.child_failed_count,
            "child_cancelled": self.child_cancelled_count,
            "estimated_cloud_cost": self.estimated_cloud_cost,
        }
        result["download_dir_display"] = download_dir.name if download_dir else ""
        return result

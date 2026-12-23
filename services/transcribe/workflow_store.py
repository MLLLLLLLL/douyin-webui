"""Thread-safe, durable storage for collect-and-transcribe workflows."""

from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit, urlunsplit

from .models import transcribe_root

from services.history_db import history_audit_disabled
from .workflow_models import (
    ManifestItemStatus,
    TranscribeWorkflow,
    WorkflowManifestItem,
    WorkflowStatus,
    WORKFLOW_ACTIVE_STATUSES,
    is_safe_workflow_id,
    is_workflow_terminal,
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log_workflow_terminal_operation(workflow: TranscribeWorkflow) -> None:
    """Write one redacted parent-workflow history record, idempotently."""
    if history_audit_disabled():
        return
    try:
        from services.history_db import HistoryDatabase

        audit_key = f"transcribe_workflow:{workflow.workflow_id}"
        db = HistoryDatabase()
        if db.operation_exists_by_audit_key(audit_key):
            return
        parsed = urlsplit(str(workflow.source_url or ""))
        # Query strings may contain short-lived tokens; retain only a stable
        # origin/path in the historical target value.
        safe_netloc = parsed.hostname or ""
        try:
            if parsed.port:
                safe_netloc = f"{safe_netloc}:{parsed.port}"
        except ValueError:
            safe_netloc = parsed.hostname or ""
        target = urlunsplit((parsed.scheme, safe_netloc, parsed.path, "", ""))
        extra = {
            "workflow_id": workflow.workflow_id,
            "source_type": workflow.source_type,
            "requested_engine": workflow.requested_engine,
            "discovered_count": workflow.discovered_count,
            "downloaded_count": workflow.downloaded_count,
            "skipped_count": workflow.skipped_count,
            "failed_count": workflow.failed_count,
            "child_done_count": workflow.child_done_count,
            "child_failed_count": workflow.child_failed_count,
            "child_cancelled_count": workflow.child_cancelled_count,
        }
        op_id = db.create_operation(
            "transcribe_workflow",
            workflow.source_type or "workflow",
            target[:300],
            extra=extra,
            audit_key=audit_key,
        )
        duration_ms = None
        try:
            created = datetime.fromisoformat(workflow.created_at)
            finished = datetime.fromisoformat(workflow.finished_at or "")
            duration_ms = int((finished - created).total_seconds() * 1000)
        except (TypeError, ValueError):
            pass
        db.finish_operation(
            op_id,
            "success" if workflow.status == WorkflowStatus.DONE.value else workflow.status,
            total_fetched=workflow.discovered_count,
            total_new=workflow.downloaded_count,
            duration_ms=duration_ms,
            error_message=(str(workflow.error)[:300] if workflow.error else None),
        )
    except Exception:
        # History is an audit side effect; a locked/unavailable history DB must
        # never make a durable workflow transition fail.
        return


class WorkflowError(Exception):
    code = "workflow_error"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class WorkflowNotTerminalError(WorkflowError):
    code = "workflow_running"


class WorkflowNotResumableError(WorkflowError):
    code = "workflow_not_resumable"


class WorkflowResumeValidationError(WorkflowError):
    code = "workflow_resume_invalid"


_ALLOWED_TRANSITIONS: dict[WorkflowStatus, frozenset[WorkflowStatus]] = {
    WorkflowStatus.PENDING: frozenset({
        WorkflowStatus.COLLECTING, WorkflowStatus.DOWNLOADING,
        WorkflowStatus.DISPATCHING, WorkflowStatus.PROCESSING,
        WorkflowStatus.CANCELLING, WorkflowStatus.CANCELLED,
        WorkflowStatus.FAILED, WorkflowStatus.INTERRUPTED,
    }),
    WorkflowStatus.COLLECTING: frozenset({
        WorkflowStatus.DOWNLOADING, WorkflowStatus.DISPATCHING,
        WorkflowStatus.CANCELLING, WorkflowStatus.FAILED,
        WorkflowStatus.INTERRUPTED,
    }),
    WorkflowStatus.DOWNLOADING: frozenset({
        WorkflowStatus.DISPATCHING, WorkflowStatus.CANCELLING,
        WorkflowStatus.FAILED, WorkflowStatus.INTERRUPTED,
    }),
    WorkflowStatus.DISPATCHING: frozenset({
        WorkflowStatus.PROCESSING, WorkflowStatus.CANCELLING,
        WorkflowStatus.DONE, WorkflowStatus.PARTIAL_FAILED,
        WorkflowStatus.FAILED, WorkflowStatus.INTERRUPTED,
    }),
    WorkflowStatus.PROCESSING: frozenset({
        WorkflowStatus.CANCELLING, WorkflowStatus.DONE,
        WorkflowStatus.PARTIAL_FAILED, WorkflowStatus.FAILED,
        WorkflowStatus.INTERRUPTED,
    }),
    WorkflowStatus.CANCELLING: frozenset({
        WorkflowStatus.CANCELLED, WorkflowStatus.INTERRUPTED,
    }),
    WorkflowStatus.INTERRUPTED: frozenset({
        WorkflowStatus.PENDING, WorkflowStatus.CANCELLED,
    }),
}


class WorkflowStore:
    """Persist workflows and per-workflow manifests under a private root.

    The store deliberately keeps manifest paths separate from the workflow
    summary.  It prevents list API callers from accidentally serialising media
    paths and allows a manifest checkpoint to be committed independently.
    """

    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root is not None else transcribe_root() / "workflows"
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._workflows: dict[str, TranscribeWorkflow] = {}
        self._manifest_cache: dict[str, list[WorkflowManifestItem]] = {}
        self._manifest_signatures: dict[str, tuple[int, int] | None] = {}
        self._manifest_dirty: set[str] = set()
        self._workflows_dirty = False
        self._last_save = 0.0
        self.load()

    def _file_path(self) -> Path:
        return self.root / "workflows.json"

    def workflow_dir(self, workflow_id: str) -> Path:
        if not is_safe_workflow_id(workflow_id):
            raise WorkflowError("invalid workflow id", code="invalid_workflow_id")
        return self.root / workflow_id

    def manifest_path(self, workflow_id: str) -> Path:
        return self.workflow_dir(workflow_id) / "media_manifest.jsonl"

    def load(self) -> None:
        path = self._file_path()
        with self._lock:
            self._workflows = {}
            self._manifest_cache.clear()
            self._manifest_signatures.clear()
            self._manifest_dirty.clear()
            self._workflows_dirty = False
            if not path.exists():
                return
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                backup = path.with_name(".workflows.json.bak")
                try:
                    path.replace(backup)
                except OSError:
                    pass
                return
            entries = payload.get("workflows", {}) if isinstance(payload, dict) else {}
            for workflow_id, raw in entries.items():
                if not isinstance(raw, dict) or raw.get("workflow_id") != workflow_id:
                    continue
                try:
                    workflow = TranscribeWorkflow.from_dict(raw)
                except (TypeError, ValueError):
                    continue
                self._workflows[workflow_id] = workflow

    def _save_locked(self, *, force: bool = True, min_interval: float = 1.0) -> None:
        now = time.monotonic()
        if not force and now - self._last_save < min_interval:
            self._workflows_dirty = True
            return
        path = self._file_path()
        data = {"workflows": {key: item.to_dict() for key, item in self._workflows.items()}}
        temp = path.with_name(f".workflows.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        self._workflows_dirty = True
        try:
            with open(temp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, ensure_ascii=False, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(path)
            self._workflows_dirty = False
            self._last_save = time.monotonic()
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _read_manifest_locked(self, workflow_id: str) -> list[WorkflowManifestItem]:
        path = self.manifest_path(workflow_id)
        try:
            stat = path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        cached = self._manifest_cache.get(workflow_id)
        if cached is not None and (
            workflow_id in self._manifest_dirty
            or self._manifest_signatures.get(workflow_id) == signature
        ):
            return cached
        result: list[WorkflowManifestItem] = []
        seen: set[str] = set()
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                item = WorkflowManifestItem.from_dict(raw)
            except (TypeError, ValueError):
                continue
            if not item.item_id or item.item_id in seen:
                continue
            seen.add(item.item_id)
            result.append(item)
        self._manifest_cache[workflow_id] = result
        self._manifest_signatures[workflow_id] = signature
        self._manifest_dirty.discard(workflow_id)
        workflow = self._workflows.get(workflow_id)
        if workflow is not None:
            self._recount_locked(workflow_id, result)
        return result

    def _write_manifest_locked(self, workflow_id: str, items: Iterable[WorkflowManifestItem]) -> None:
        path = self.manifest_path(workflow_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        item_list = list(items)
        temp = path.with_name(f".manifest.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(temp, "w", encoding="utf-8") as handle:
                for item in item_list:
                    handle.write(json.dumps(item.to_dict(), ensure_ascii=False, separators=(",", ":")))
                    handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(path)
            self._manifest_cache[workflow_id] = item_list
            try:
                stat = path.stat()
                self._manifest_signatures[workflow_id] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                self._manifest_signatures[workflow_id] = None
            self._manifest_dirty.discard(workflow_id)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def create_workflow(self, workflow: TranscribeWorkflow) -> TranscribeWorkflow:
        if not is_safe_workflow_id(workflow.workflow_id):
            raise WorkflowError("invalid workflow id", code="invalid_workflow_id")
        with self._lock:
            if workflow.workflow_id in self._workflows:
                raise WorkflowError("workflow already exists", code="workflow_exists")
            WorkflowStatus(workflow.status)
            now = _now_iso()
            workflow.created_at = workflow.created_at or now
            workflow.updated_at = workflow.updated_at or workflow.created_at
            self.workflow_dir(workflow.workflow_id).mkdir(parents=True, exist_ok=True)
            self._workflows[workflow.workflow_id] = workflow
            self._write_manifest_locked(workflow.workflow_id, [])
            self._save_locked()
            return workflow

    def get_workflow(self, workflow_id: str) -> Optional[TranscribeWorkflow]:
        with self._lock:
            return self._workflows.get(workflow_id)

    def list_workflows(self, limit: int = 50, offset: int = 0) -> dict:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        with self._lock:
            entries = sorted(self._workflows.values(), key=lambda item: item.created_at, reverse=True)
            return {
                "items": [item.public_dict() for item in entries[offset:offset + limit]],
                "total": len(entries),
            }

    def get_manifest_items(self, workflow_id: str, *, public: bool = False) -> list:
        with self._lock:
            if workflow_id not in self._workflows:
                raise KeyError(f"workflow not found: {workflow_id}")
            items = self._read_manifest_locked(workflow_id)
            return [item.public_dict() if public else item for item in items]

    def get_manifest_item(self, workflow_id: str, item_id: str) -> Optional[WorkflowManifestItem]:
        for item in self.get_manifest_items(workflow_id):
            if item.item_id == item_id:
                return copy.deepcopy(item)
        return None

    def _touch_locked(self, workflow: TranscribeWorkflow) -> None:
        workflow.updated_at = _now_iso()

    def _adjust_counts_locked(self, workflow: TranscribeWorkflow, item: WorkflowManifestItem, delta: int) -> None:
        if item.status == ManifestItemStatus.DOWNLOADED.value:
            workflow.downloaded_count += delta
        elif item.status == ManifestItemStatus.SKIPPED.value:
            workflow.skipped_count += delta
        elif item.status == ManifestItemStatus.FAILED.value:
            workflow.failed_count += delta
        if item.child_status == "done":
            workflow.child_done_count += delta
        elif item.child_status == "failed":
            workflow.child_failed_count += delta
        elif item.child_status in {"cancelled", "interrupted"}:
            workflow.child_cancelled_count += delta

    def _merge_manifest_item_locked(
        self,
        items: list[WorkflowManifestItem],
        item: WorkflowManifestItem,
        now: str,
    ) -> Optional[WorkflowManifestItem]:
        """把 item 合并进列表；返回被替换的旧条目（新增时返回 None）。"""
        for index, current in enumerate(items):
            # ``aweme_id`` is the stable work identity.  Some collectors
            # may decorate an item id differently between pages/retries;
            # allowing those records to append would create duplicate
            # downloads and child tasks for one work.
            same_aweme = bool(item.aweme_id and current.aweme_id and item.aweme_id == current.aweme_id)
            if current.item_id != item.item_id and not same_aweme:
                continue
            if current.item_id != item.item_id:
                item.item_id = current.item_id
            # Adapter callbacks must never erase a previously persisted
            # idempotency relation or an existing retry count.
            item.child_task_id = item.child_task_id or current.child_task_id
            item.child_status = item.child_status or current.child_status
            item.retry_count = max(item.retry_count, current.retry_count)
            # A discovery/download progress callback can arrive after a
            # durable downloaded record (for example after a retry
            # resumes paging).  Do not regress its validated media or
            # make the existing child look dispatchable again.
            if (
                current.status == ManifestItemStatus.DOWNLOADED.value
                and item.status in {
                    ManifestItemStatus.DISCOVERED.value,
                    ManifestItemStatus.DOWNLOADING.value,
                }
            ):
                item.status = current.status
                item.relative_path = current.relative_path
                item.size_bytes = current.size_bytes
                item.duration_sec = current.duration_sec
            item.created_at = current.created_at or now
            item.updated_at = now
            items[index] = item
            return current
        item.created_at = item.created_at or now
        item.updated_at = now
        items.append(item)
        return None

    def _recount_locked(self, workflow_id: str, items: list[WorkflowManifestItem] | None = None) -> None:
        workflow = self._workflows[workflow_id]
        values = items if items is not None else self._read_manifest_locked(workflow_id)
        workflow.discovered_count = len(values)
        workflow.downloaded_count = sum(item.status == ManifestItemStatus.DOWNLOADED.value for item in values)
        workflow.skipped_count = sum(item.status == ManifestItemStatus.SKIPPED.value for item in values)
        workflow.failed_count = sum(item.status == ManifestItemStatus.FAILED.value for item in values)
        workflow.child_done_count = sum(item.child_status == "done" for item in values)
        workflow.child_failed_count = sum(item.child_status == "failed" for item in values)
        workflow.child_cancelled_count = sum(item.child_status in {"cancelled", "interrupted"} for item in values)

    def upsert_manifest_item(
        self, workflow_id: str, item: WorkflowManifestItem, *, flush: bool = True
    ) -> WorkflowManifestItem:
        if not item.item_id:
            raise WorkflowError("manifest item id is required", code="invalid_manifest_item")
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            items = self._read_manifest_locked(workflow_id)
            now = _now_iso()
            previous = self._merge_manifest_item_locked(items, item, now)
            workflow.discovered_count = len(items)
            if previous is None:
                self._adjust_counts_locked(workflow, item, 1)
            else:
                self._adjust_counts_locked(workflow, previous, -1)
                self._adjust_counts_locked(workflow, item, 1)
            self._touch_locked(workflow)
            self._manifest_dirty.add(workflow_id)
            if flush:
                self._write_manifest_locked(workflow_id, items)
                self._save_locked()
            else:
                self._save_locked(force=False)
            return item

    def bulk_upsert_manifest_items(
        self, workflow_id: str, items: Iterable[WorkflowManifestItem], *, flush: bool = True
    ) -> None:
        """一次写入合并整批条目，避免采集结束后逐条 upsert 的 O(N²) 写放大。"""
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            manifest = self._read_manifest_locked(workflow_id)
            now = _now_iso()
            for item in items:
                if not item.item_id:
                    continue
                self._merge_manifest_item_locked(manifest, item, now)
            self._recount_locked(workflow_id, manifest)
            self._touch_locked(workflow)
            self._manifest_dirty.add(workflow_id)
            if flush:
                self._write_manifest_locked(workflow_id, manifest)
                self._save_locked()
            else:
                self._save_locked(force=False)

    def flush(self, workflow_id: Optional[str] = None) -> None:
        """把内存中的脏清单/工作流摘要落盘（进度更新按秒节流后调用）。"""
        with self._lock:
            pending = [workflow_id] if workflow_id else list(self._manifest_dirty)
            for pending_id in pending:
                self._flush_manifest_locked(pending_id)
            if self._workflows_dirty or workflow_id is None:
                self._save_locked(force=True)

    def _flush_manifest_locked(self, workflow_id: str) -> None:
        if workflow_id in self._manifest_dirty:
            self._write_manifest_locked(workflow_id, self._read_manifest_locked(workflow_id))

    def update_manifest_item(
        self, workflow_id: str, item_id: str, *, flush: bool = True, **fields
    ) -> WorkflowManifestItem:
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            items = self._read_manifest_locked(workflow_id)
            for item in items:
                if item.item_id == item_id:
                    previous = copy.deepcopy(item)
                    for key, value in fields.items():
                        if hasattr(item, key):
                            setattr(item, key, value)
                    item.updated_at = _now_iso()
                    self._adjust_counts_locked(workflow, previous, -1)
                    self._adjust_counts_locked(workflow, item, 1)
                    self._touch_locked(workflow)
                    self._manifest_dirty.add(workflow_id)
                    if flush:
                        self._write_manifest_locked(workflow_id, items)
                        self._save_locked()
                    else:
                        self._save_locked(force=False)
                    return item
        raise KeyError(f"manifest item not found: {item_id}")

    def set_manifest_child(self, workflow_id: str, item_id: str, task_id: str, status: str = "pending") -> WorkflowManifestItem:
        return self.update_manifest_item(
            workflow_id, item_id, child_task_id=task_id, child_status=status
        )

    def update(self, workflow_id: str, *, persist: bool = True, **fields) -> TranscribeWorkflow:
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            if "status" in fields:
                raise WorkflowError("use transition for status updates", code="invalid_workflow_update")
            for key, value in fields.items():
                if hasattr(workflow, key):
                    setattr(workflow, key, value)
            self._touch_locked(workflow)
            if persist:
                self._save_locked()
            else:
                self._save_locked(force=False)
            return workflow

    def transition(self, workflow_id: str, to_status: str, *, error: Optional[dict] = None) -> TranscribeWorkflow:
        target = WorkflowStatus(to_status)
        terminal_snapshot = None
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            source = WorkflowStatus(workflow.status)
            if source == target:
                return workflow
            if target not in _ALLOWED_TRANSITIONS.get(source, frozenset()):
                raise WorkflowError(
                    f"invalid workflow status transition: {source.value} -> {target.value}",
                    code="invalid_workflow_transition",
                )
            workflow.status = target.value
            workflow.current_stage = target.value
            if error is not None:
                workflow.error = error
            if is_workflow_terminal(target):
                workflow.finished_at = _now_iso()
                workflow.progress = 1.0
                terminal_snapshot = workflow
            self._touch_locked(workflow)
            self._flush_manifest_locked(workflow_id)
            self._save_locked()
        if terminal_snapshot is not None:
            _log_workflow_terminal_operation(terminal_snapshot)
        return workflow

    def request_cancel(self, workflow_id: str) -> TranscribeWorkflow:
        terminal_snapshot = None
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            if is_workflow_terminal(workflow.status):
                return workflow
            workflow.cancel_requested = True
            if workflow.status == WorkflowStatus.PENDING.value:
                workflow.status = WorkflowStatus.CANCELLED.value
                workflow.finished_at = _now_iso()
                workflow.progress = 1.0
                terminal_snapshot = workflow
            elif workflow.status != WorkflowStatus.CANCELLING.value:
                workflow.status = WorkflowStatus.CANCELLING.value
                workflow.current_stage = WorkflowStatus.CANCELLING.value
            self._touch_locked(workflow)
            self._flush_manifest_locked(workflow_id)
            self._save_locked()
        if terminal_snapshot is not None:
            _log_workflow_terminal_operation(terminal_snapshot)
        return workflow

    def resume(self, workflow_id: str) -> TranscribeWorkflow:
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            if workflow.status != WorkflowStatus.INTERRUPTED.value:
                raise WorkflowNotResumableError("only interrupted workflows can resume")
            workflow.status = WorkflowStatus.PENDING.value
            workflow.current_stage = WorkflowStatus.PENDING.value
            workflow.cancel_requested = False
            workflow.finished_at = None
            self._touch_locked(workflow)
            self._flush_manifest_locked(workflow_id)
            self._save_locked()
            return workflow

    def abandon(self, workflow_id: str, reason: str = "") -> TranscribeWorkflow:
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            if workflow.status != WorkflowStatus.INTERRUPTED.value:
                raise WorkflowNotResumableError("only interrupted workflows can be abandoned")
            workflow.status = WorkflowStatus.CANCELLED.value
            workflow.current_stage = WorkflowStatus.CANCELLED.value
            workflow.error = {"code": "abandoned", "message": reason or "workflow abandoned"}
            workflow.finished_at = _now_iso()
            workflow.progress = 1.0
            self._touch_locked(workflow)
            self._flush_manifest_locked(workflow_id)
            self._save_locked()
        _log_workflow_terminal_operation(workflow)
        return workflow

    def requeue_for_retry(self, workflow_id: str) -> TranscribeWorkflow:
        """Reset a terminal workflow after its failed child links were cleared.

        This is deliberately narrower than a generic terminal-state mutation:
        callers must first update concrete manifest items and may only use it
        for a failed/partial/cancelled workflow.
        """
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                raise KeyError(f"workflow not found: {workflow_id}")
            if workflow.status not in {
                WorkflowStatus.FAILED.value,
                WorkflowStatus.PARTIAL_FAILED.value,
                WorkflowStatus.CANCELLED.value,
            }:
                raise WorkflowNotResumableError("workflow cannot be retried")
            workflow.status = WorkflowStatus.PENDING.value
            workflow.current_stage = WorkflowStatus.PENDING.value
            workflow.cancel_requested = False
            workflow.error = None
            workflow.finished_at = None
            workflow.progress = min(workflow.progress, 0.45)
            self._touch_locked(workflow)
            self._save_locked()
            return workflow

    def recover_on_startup(self) -> list[str]:
        """Return unclaimed pending workflows and interrupt every active lease."""
        pending: list[str] = []
        with self._lock:
            for workflow in self._workflows.values():
                if workflow.status == WorkflowStatus.PENDING.value:
                    pending.append(workflow.workflow_id)
                    continue
                if WorkflowStatus(workflow.status) in WORKFLOW_ACTIVE_STATUSES:
                    checkpoint = dict(workflow.checkpoint or {})
                    # The persisted status is the only reliable recovery hint
                    # if the process stopped between two finer-grained
                    # checkpoint writes.  Keep it before replacing status.
                    checkpoint["interrupted_from"] = workflow.status
                    checkpoint.setdefault("phase", workflow.status)
                    workflow.checkpoint = checkpoint
                    workflow.status = WorkflowStatus.INTERRUPTED.value
                    workflow.current_stage = WorkflowStatus.INTERRUPTED.value
                    workflow.finished_at = _now_iso()
                    self._touch_locked(workflow)
            self._save_locked()
        return pending

    def profile_ref_count(self, profile_id: str) -> int:
        if not profile_id:
            return 0
        with self._lock:
            return sum(
                1
                for workflow in self._workflows.values()
                if workflow.api_profile_id == profile_id
                # Every non-done workflow may still be resumed or retried
                # with its original model snapshot. Deleting a referenced
                # profile would otherwise make that durable operation fail
                # later and silently change the user's recovery options.
                and workflow.status != WorkflowStatus.DONE.value
            )

    def delete_workflow(self, workflow_id: str) -> None:
        with self._lock:
            workflow = self._workflows.get(workflow_id)
            if workflow is None:
                return
            if not is_workflow_terminal(workflow.status):
                raise WorkflowNotTerminalError("workflow is still running")
            directory = self.workflow_dir(workflow_id)
            if directory.exists():
                shutil.rmtree(directory)
            del self._workflows[workflow_id]
            self._save_locked()

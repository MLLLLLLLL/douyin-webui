"""Orchestration for durable collection-to-transcription workflows."""

from __future__ import annotations

import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from loguru import logger

from .models import TaskStatus, TranscribeTask, is_terminal
from .limits import cloud_duration_limit_message, exceeds_cloud_duration_limit
from .workflow_models import (
    MEDIA_SUFFIXES,
    CollectionItem,
    ManifestItemStatus,
    TranscribeWorkflow,
    WorkflowManifestItem,
    WorkflowStatus,
)
from .workflow_store import WorkflowNotResumableError, WorkflowResumeValidationError


# 云端时长上限见 services/transcribe/limits.py（与创建路由、runner 二次校验共用）


def _task_id() -> str:
    return "t_wf_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:12]


class WorkflowRunner:
    """Runs short workflow orchestration turns.

    It never waits for the existing ``TranscribeQueueWorker``.  Once child
    tasks have been persisted and submitted, this runner returns; a later
    turn aggregates their durable state.
    """

    def __init__(self, workflow_store, task_store, task_worker, adapter):
        self.workflow_store = workflow_store
        self.task_store = task_store
        self.task_worker = task_worker
        self.adapter = adapter
        self._progress_flushed: dict[str, float] = {}

    def _manifest_path(self, workflow: TranscribeWorkflow, item: WorkflowManifestItem) -> Path:
        """Resolve an internal manifest media path without opening a generic path bypass."""
        if not item.relative_path:
            raise ValueError("manifest item has no media path")
        root = Path(workflow.download_dir).expanduser().resolve()
        candidate = (root / item.relative_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("manifest path leaves workflow download directory") from exc
        if not candidate.is_file() or candidate.suffix.lower() not in MEDIA_SUFFIXES:
            raise ValueError("manifest media file is missing or unsupported")
        if candidate.stat().st_size <= 0:
            raise ValueError("manifest media file is empty")
        return candidate

    @staticmethod
    def _child_is_active(status: str) -> bool:
        return status in {
            TaskStatus.PENDING.value,
            TaskStatus.EXTRACTING.value,
            TaskStatus.TRANSCRIBING.value,
            TaskStatus.EXPORTING.value,
            TaskStatus.CANCELLING.value,
        }

    def _is_cancelled(self, workflow_id: str, cancel_event: threading.Event) -> bool:
        workflow = self.workflow_store.get_workflow(workflow_id)
        return bool(cancel_event.is_set() or workflow is None or workflow.cancel_requested)

    def _on_item_progress(self, workflow_id: str, payload: dict) -> None:
        """Persist adapter callbacks.  Paths remain internal in the manifest."""
        item_id = str(payload.get("item_id") or "")
        if not item_id:
            return
        stage = str(payload.get("stage") or ManifestItemStatus.DISCOVERED.value)
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            return
        # Discovery and download are separate, user-visible phases.  The
        # adapter emits the first download callback before the actual media
        # transfer, so the parent can become observable immediately.
        if stage == ManifestItemStatus.DOWNLOADING.value and workflow.status == WorkflowStatus.COLLECTING.value:
            self.workflow_store.transition(workflow_id, WorkflowStatus.DOWNLOADING.value)
        current = self.workflow_store.get_manifest_item(workflow_id, item_id)
        if current is None:
            current = WorkflowManifestItem(item_id=item_id, aweme_id=item_id)
        if stage in {value.value for value in ManifestItemStatus}:
            current.status = stage
        if payload.get("media_path"):
            workflow = self.workflow_store.get_workflow(workflow_id)
            if workflow:
                converted = CollectionItem(
                    item_id=current.item_id,
                    aweme_id=current.aweme_id,
                    title=current.title,
                    source_url=current.source_url,
                    status=current.status,
                    media_path=str(payload["media_path"]),
                    size_bytes=payload.get("bytes_done"),
                    error_code=str(payload.get("error_code") or ""),
                    error_message=str(payload.get("error_message") or ""),
                ).to_manifest_item(Path(workflow.download_dir))
                current.relative_path = converted.relative_path
                current.size_bytes = converted.size_bytes
                if converted.status == ManifestItemStatus.FAILED.value:
                    current.status = converted.status
                    current.error_code = converted.error_code
                    current.error_message = converted.error_message
        current.error_code = str(payload.get("error_code") or current.error_code)
        current.error_message = str(payload.get("error_message") or current.error_message)
        try:
            self.workflow_store.upsert_manifest_item(workflow_id, current, flush=False)
        except KeyError:
            return
        # Collection totals are discovered incrementally.  Use a bounded
        # phase-local estimate rather than presenting an invented byte total
        # when the downloader cannot report content length.
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow and workflow.status in {WorkflowStatus.COLLECTING.value, WorkflowStatus.DOWNLOADING.value}:
            total = max(workflow.discovered_count, 1)
            completed = workflow.downloaded_count + workflow.skipped_count + workflow.failed_count
            # 0.05~0.40 is reserved for collection/download; dispatch starts
            # at 0.45 and child-task aggregation owns the remaining range.
            progress = 0.10 + 0.30 * (completed / total)
            self.workflow_store.update(
                workflow_id,
                persist=False,
                progress=max(workflow.progress, min(progress, 0.40)),
                current_stage=(
                    WorkflowStatus.DOWNLOADING.value
                    if workflow.status == WorkflowStatus.DOWNLOADING.value
                    else WorkflowStatus.COLLECTING.value
                ),
            )
            now = time.monotonic()
            # 进度回调可能每个作品触发多次；按秒合并落盘，采集结束/状态切换时强制 flush。
            if now - self._progress_flushed.get(workflow_id, 0.0) >= 1.0:
                self.workflow_store.flush(workflow_id)
                self._progress_flushed[workflow_id] = now

    def _persist_collection_result(self, workflow: TranscribeWorkflow, result) -> None:
        items = [
            collection_item.to_manifest_item(Path(workflow.download_dir))
            for collection_item in result.items
        ]
        self.workflow_store.bulk_upsert_manifest_items(workflow.workflow_id, items, flush=True)

    def _checkpoint(self, workflow_id: str, **updates) -> None:
        """Atomically replace the small orchestration checkpoint object."""
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            return
        checkpoint = dict(workflow.checkpoint or {})
        checkpoint.update(updates)
        self.workflow_store.update(workflow_id, checkpoint=checkpoint)

    def _prepare_collection_resume(self, workflow: TranscribeWorkflow) -> None:
        """Reuse validated partial downloads when recovery must collect again."""
        reusable = {
            item.item_id: item.relative_path
            for item in self.workflow_store.get_manifest_items(workflow.workflow_id)
            if item.status == ManifestItemStatus.DOWNLOADED.value and item.relative_path
        }
        checkpoint = dict(workflow.checkpoint or {})
        if reusable:
            checkpoint["reuse_items"] = reusable
        checkpoint["phase"] = WorkflowStatus.COLLECTING.value
        checkpoint.pop("interrupted_from", None)
        self.workflow_store.update(workflow.workflow_id, checkpoint=checkpoint)

    def _collect(self, workflow: TranscribeWorkflow, cancel_event: threading.Event) -> bool:
        self.workflow_store.transition(workflow.workflow_id, WorkflowStatus.COLLECTING.value)
        self._checkpoint(workflow.workflow_id, phase=WorkflowStatus.COLLECTING.value)
        self.workflow_store.update(workflow.workflow_id, progress=max(workflow.progress, 0.05), current_stage="collecting")
        result = self.adapter.collect(
            workflow,
            cancel_event,
            lambda payload: self._on_item_progress(workflow.workflow_id, payload),
        )
        workflow = self.workflow_store.get_workflow(workflow.workflow_id)
        if workflow is None:
            return False
        self._persist_collection_result(workflow, result)
        if result.cancelled or self._is_cancelled(workflow.workflow_id, cancel_event):
            self._finish_cancel(workflow.workflow_id)
            return False
        if result.error_code and not result.items:
            self.workflow_store.transition(
                workflow.workflow_id,
                WorkflowStatus.FAILED.value,
                error={"code": result.error_code, "message": result.error_message or "collection failed"},
            )
            return False
        checkpoint = dict(workflow.checkpoint or {})
        checkpoint["phase"] = "collected"
        checkpoint.pop("retry_collection", None)
        checkpoint.pop("reuse_item_ids", None)
        checkpoint.pop("reuse_items", None)
        checkpoint.pop("interrupted_from", None)
        self.workflow_store.update(workflow.workflow_id, checkpoint=checkpoint)
        return True

    def _mirror_child_transcripts(self, workflow: TranscribeWorkflow, item: WorkflowManifestItem,
                                  task: TranscribeTask) -> None:
        """Copy finished child transcripts next to the downloaded media."""
        try:
            dest = self._manifest_path(workflow, item).parent
            task_dir = Path(self.task_store.root) / task.task_id
            for fmt in ("md", "csv", "srt", "txt"):
                source = task_dir / f"transcript.{fmt}"
                if not source.is_file():
                    continue
                target = dest / f"transcript.{fmt}"
                try:
                    if target.is_file() and target.stat().st_mtime_ns >= source.stat().st_mtime_ns:
                        continue
                except OSError:
                    pass
                temporary = dest / f".transcript.{fmt}.{uuid.uuid4().hex[:8]}.tmp"
                shutil.copy2(source, temporary)
                temporary.replace(target)
        except Exception as exc:
            logger.warning(f"[workflow] 拷贝子任务文稿失败: {exc}")

    def _create_child_task(self, workflow: TranscribeWorkflow, item: WorkflowManifestItem) -> Optional[str]:
        workflow = self.workflow_store.get_workflow(workflow.workflow_id) or workflow
        # A persisted child link reserves this manifest item already. Recovery
        # may have stopped after the link write but before task persistence;
        # rebuild that exact task without charging the batch budget again.
        reserved_task_id = item.child_task_id or ""
        existing_task = self.task_store.get_task(reserved_task_id) if reserved_task_id else None
        if existing_task is not None:
            self._within_cloud_budget(workflow, item)
            if existing_task.status == TaskStatus.PENDING.value:
                self.task_worker.submit(existing_task.task_id)
            return existing_task.task_id
        try:
            media_path = self._manifest_path(workflow, item)
        except Exception as exc:
            self.workflow_store.update_manifest_item(
                workflow.workflow_id,
                item.item_id,
                status=ManifestItemStatus.FAILED.value,
                error_code="manifest_media_invalid",
                error_message=str(exc)[:300],
            )
            return None
        if not self._within_cloud_budget(workflow, item):
            return None
        if not self._validate_cloud_media_limits(workflow, item):
            return None
        # Reuse an already checkpointed id if a process stopped between
        # manifest persistence and ``TranscribeTaskStore.create_task``.
        task_id = reserved_task_id or _task_id()
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        task = TranscribeTask(
            task_id=task_id,
            source={
                "type": "workflow_manifest",
                "workflow_id": workflow.workflow_id,
                "manifest_item_id": item.item_id,
                "display_name": item.title or media_path.name,
            },
            resolved_path=str(media_path),
            action="transcribe",
            requested_engine=workflow.requested_engine,
            api_profile_id=workflow.api_profile_id,
            api_model_id=workflow.api_model_id,
            api_profile_name=workflow.api_profile_name,
            api_model_display_name=workflow.api_model_display_name,
            whisper_model=workflow.whisper_model,
            retain_audio=workflow.retain_audio,
            media_duration_sec=item.duration_sec,
            media_size_bytes=item.size_bytes or os.path.getsize(media_path),
            created_at=now,
            updated_at=now,
        )
        # Persist the relationship before touching the task store.  A crash
        # after this checkpoint leaves a known task id; the next dispatch turn
        # creates that missing task once.  A crash after ``create_task`` leaves
        # a pending task that is simply submitted, never duplicated.
        self.workflow_store.set_manifest_child(
            workflow.workflow_id, item.item_id, task_id, TaskStatus.PENDING.value
        )
        self.task_store.create_task(task)
        self.task_worker.submit(task_id)
        if workflow.requested_engine in {"qwen_audio_flash", "mimo_asr"}:
            rate = float((workflow.model_snapshot or {}).get("estimated_cost_per_minute") or 0.0)
            estimate = sum(
                max(0.0, float(candidate.duration_sec or 0.0)) / 60.0 * rate
                for candidate in self.workflow_store.get_manifest_items(workflow.workflow_id)
                if candidate.child_task_id
            )
            self.workflow_store.update(workflow.workflow_id, estimated_cloud_cost=round(estimate, 6))
        return task_id

    def _within_cloud_budget(self, workflow: TranscribeWorkflow, item: WorkflowManifestItem) -> bool:
        """Stop creating new cloud children once durable batch budgets are met."""
        workflow = self.workflow_store.get_workflow(workflow.workflow_id) or workflow
        if workflow.requested_engine not in {"qwen_audio_flash", "mimo_asr"}:
            return True
        # Rebuild the estimate from durable manifest/child relations before
        # every admission check.  This closes the crash window between child
        # task creation and the separate aggregate-cost checkpoint write.
        rate = float((workflow.model_snapshot or {}).get("estimated_cost_per_minute") or 0.0)
        persisted_estimate = round(
            sum(
                max(0.0, float(candidate.duration_sec or 0.0)) / 60.0 * rate
                for candidate in self.workflow_store.get_manifest_items(workflow.workflow_id)
                if candidate.child_task_id
            ),
            6,
        ) if rate > 0 else 0.0
        if abs(persisted_estimate - float(workflow.estimated_cloud_cost or 0.0)) > 1e-9:
            self.workflow_store.update(workflow.workflow_id, estimated_cloud_cost=persisted_estimate)
            workflow.estimated_cloud_cost = persisted_estimate
        if item.child_task_id:
            return True
        submitted = sum(
            1
            for candidate in self.workflow_store.get_manifest_items(workflow.workflow_id)
            if candidate.child_task_id
        )
        if workflow.max_cloud_files > 0 and submitted >= workflow.max_cloud_files:
            self.workflow_store.update_manifest_item(
                workflow.workflow_id,
                item.item_id,
                status=ManifestItemStatus.FAILED.value,
                error_code="cloud_batch_limit_reached",
                error_message="已达到本工作流云端转写文件数上限",
            )
            return False
        duration = max(0.0, float(item.duration_sec or 0.0))
        estimate = duration / 60.0 * rate if rate > 0 and duration > 0 else 0.0
        if workflow.max_estimated_cost is not None and estimate > 0:
            if workflow.estimated_cloud_cost + estimate > workflow.max_estimated_cost:
                self.workflow_store.update_manifest_item(
                    workflow.workflow_id,
                    item.item_id,
                    status=ManifestItemStatus.FAILED.value,
                    error_code="cloud_budget_exceeded",
                    error_message="预计云端转写费用已达到本工作流上限",
                )
                return False
        return True

    def validate_resume(self, workflow_id: str) -> None:
        """Validate durable inputs before an interrupted workflow is resumed."""
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            raise KeyError(f"workflow not found: {workflow_id}")
        if workflow.status != WorkflowStatus.INTERRUPTED.value:
            raise WorkflowNotResumableError("only interrupted workflows can resume")
        if workflow.manifest_version != 1:
            raise WorkflowResumeValidationError("manifest version is unsupported")
        for item in self.workflow_store.get_manifest_items(workflow_id):
            if item.status != ManifestItemStatus.DOWNLOADED.value:
                continue
            try:
                media_path = self._manifest_path(workflow, item)
            except Exception as exc:
                raise WorkflowResumeValidationError("工作流媒体清单校验失败") from exc
            probe = getattr(self.adapter, "_media_probe", None)
            if callable(probe):
                try:
                    details = probe(str(media_path))
                except Exception as exc:
                    raise WorkflowResumeValidationError("工作流媒体无法重新校验") from exc
                if not details.get("has_audio"):
                    raise WorkflowResumeValidationError("工作流媒体没有音频轨道")
        if workflow.api_profile_id and workflow.requested_engine in {"qwen_audio_flash", "mimo_asr"}:
            from services.api_profiles import get_api_profile_service

            service = get_api_profile_service()
            try:
                service.get(workflow.api_profile_id)
            except Exception as exc:
                raise WorkflowResumeValidationError("原工作流云端 Profile 已不可用") from exc

    def _validate_cloud_media_limits(
        self, workflow: TranscribeWorkflow, item: WorkflowManifestItem
    ) -> bool:
        """Reject known cloud overages before a child can upload audio.

        ``duration_sec`` comes from the adapter's ffprobe validation.  It is
        optional for historical entries; when absent, the provider retains its
        own post-extraction byte check as a final guard.
        """
        duration = item.duration_sec
        if duration is None:
            return True
        try:
            duration = float(duration)
        except (TypeError, ValueError):
            return True
        # 云引擎已内置自动分片，仅拦截超过成本保护上限的媒体（上限与 API/runner 共用）
        if exceeds_cloud_duration_limit(workflow.requested_engine, duration):
            self.workflow_store.update_manifest_item(
                workflow.workflow_id,
                item.item_id,
                status=ManifestItemStatus.FAILED.value,
                error_code="cloud_input_too_large",
                error_message=cloud_duration_limit_message(workflow.requested_engine, duration),
            )
            return False
        return True

    def create_child_task(self, workflow_id: str, item_id: str) -> Optional[str]:
        """Public idempotent child creation hook for API integrations/tests."""
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            raise KeyError(f"workflow not found: {workflow_id}")
        item = self.workflow_store.get_manifest_item(workflow_id, item_id)
        if item is None:
            raise KeyError(f"manifest item not found: {item_id}")
        if item.child_task_id:
            return item.child_task_id
        return self._create_child_task(workflow, item)

    def _dispatch(self, workflow: TranscribeWorkflow, cancel_event: threading.Event) -> None:
        current = self.workflow_store.get_workflow(workflow.workflow_id)
        if current is None:
            return
        if current.status != WorkflowStatus.DISPATCHING.value:
            self.workflow_store.transition(workflow.workflow_id, WorkflowStatus.DISPATCHING.value)
        self._checkpoint(workflow.workflow_id, phase=WorkflowStatus.DISPATCHING.value)
        self.workflow_store.update(workflow.workflow_id, progress=max(current.progress, 0.45), current_stage="dispatching")
        for item in self.workflow_store.get_manifest_items(workflow.workflow_id):
            if self._is_cancelled(workflow.workflow_id, cancel_event):
                self._finish_cancel(workflow.workflow_id)
                return
            if item.status != ManifestItemStatus.DOWNLOADED.value:
                continue
            self._checkpoint(workflow.workflow_id, next_item_id=item.item_id)
            if item.child_task_id:
                task = self.task_store.get_task(item.child_task_id)
                if task is not None:
                    self.workflow_store.update_manifest_item(
                        workflow.workflow_id, item.item_id, child_status=task.status
                    )
                    if task.status == TaskStatus.INTERRUPTED.value:
                        # The single-media store marks an in-flight task as
                        # terminal ``interrupted`` during process recovery.
                        # Reuse that durable child id, but put the same task
                        # back into its queue instead of creating a duplicate.
                        self.task_store.update(
                            task.task_id,
                            status=TaskStatus.PENDING.value,
                            finished_at=None,
                            error=None,
                        )
                        self.workflow_store.update_manifest_item(
                            workflow.workflow_id,
                            item.item_id,
                            child_status=TaskStatus.PENDING.value,
                        )
                        self.task_worker.submit(task.task_id)
                    elif task.status == TaskStatus.PENDING.value:
                        self.task_worker.submit(task.task_id)
                    continue
            self._create_child_task(workflow, item)
        self._checkpoint(workflow.workflow_id, phase=WorkflowStatus.PROCESSING.value, next_item_id="")
        self.refresh(workflow.workflow_id, cancel_event=cancel_event)

    def _finish_cancel(self, workflow_id: str) -> None:
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None or workflow.status == WorkflowStatus.CANCELLED.value:
            return
        active_child = False
        for item in self.workflow_store.get_manifest_items(workflow_id):
            if not item.child_task_id:
                continue
            task = self.task_store.get_task(item.child_task_id)
            if task is not None and not is_terminal(task.status):
                self.task_worker.cancel(task.task_id)
                self.workflow_store.update_manifest_item(workflow_id, item.item_id, child_status="cancelling")
                active_child = True
        current = self.workflow_store.get_workflow(workflow_id)
        if current and current.status != WorkflowStatus.CANCELLING.value:
            try:
                self.workflow_store.transition(workflow_id, WorkflowStatus.CANCELLING.value)
            except Exception:
                pass
        # Existing ASR cancellation is cooperative.  Do not announce a
        # workflow cancellation until all child tasks reached their own safe
        # terminal state; a later refresh performs the final transition.
        if active_child:
            return
        current = self.workflow_store.get_workflow(workflow_id)
        if current and current.status == WorkflowStatus.CANCELLING.value:
            self.workflow_store.transition(workflow_id, WorkflowStatus.CANCELLED.value)

    def refresh(self, workflow_id: str, cancel_event: Optional[threading.Event] = None) -> str:
        """Synchronise child state and compute a terminal aggregate if possible."""
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            return "missing"
        if workflow.cancel_requested or (cancel_event and cancel_event.is_set()):
            self._finish_cancel(workflow_id)
            current = self.workflow_store.get_workflow(workflow_id)
            return current.status if current else "missing"
        items = self.workflow_store.get_manifest_items(workflow_id)
        active_children = False
        for item in items:
            if not item.child_task_id:
                continue
            task = self.task_store.get_task(item.child_task_id)
            if task is None:
                self.workflow_store.update_manifest_item(
                    workflow_id, item.item_id, child_status="failed",
                    status=ManifestItemStatus.FAILED.value,
                    error_code="child_task_missing", error_message="linked child task no longer exists",
                )
                continue
            if item.child_status != task.status:
                self.workflow_store.update_manifest_item(workflow_id, item.item_id, child_status=task.status)
            if task.status == TaskStatus.DONE.value:
                self._mirror_child_transcripts(workflow, item, task)
            active_children = active_children or self._child_is_active(task.status)
        workflow = self.workflow_store.get_workflow(workflow_id)
        items = self.workflow_store.get_manifest_items(workflow_id)
        downloadable = [item for item in items if item.status == ManifestItemStatus.DOWNLOADED.value]
        successful = sum(item.child_status == TaskStatus.DONE.value for item in downloadable)
        child_errors = sum(
            item.child_status in {TaskStatus.FAILED.value, TaskStatus.CANCELLED.value, TaskStatus.INTERRUPTED.value}
            for item in downloadable
        )
        collection_errors = sum(
            item.status in {ManifestItemStatus.FAILED.value, ManifestItemStatus.CANCELLED.value}
            for item in items
        )
        pending_dispatch = any(item.status == ManifestItemStatus.DOWNLOADED.value and not item.child_task_id for item in items)
        if active_children or pending_dispatch:
            if workflow.status != WorkflowStatus.PROCESSING.value:
                try:
                    self.workflow_store.transition(workflow_id, WorkflowStatus.PROCESSING.value)
                except Exception:
                    pass
            total = max(1, len(downloadable))
            self._checkpoint(workflow_id, phase=WorkflowStatus.PROCESSING.value)
            self.workflow_store.update(workflow_id, progress=max(workflow.progress, 0.5 + 0.45 * (successful / total)), current_stage="processing")
            return WorkflowStatus.PROCESSING.value
        # A homepage with no video works (or only explicitly skipped image
        # notes) completed collection normally.  It has no child task, but is
        # not a failed workflow.
        if not downloadable and not items:
            target = WorkflowStatus.DONE.value
        elif not downloadable and items and not any(
            item.status in {ManifestItemStatus.FAILED.value, ManifestItemStatus.CANCELLED.value}
            for item in items
        ):
            target = WorkflowStatus.DONE.value
        elif successful and not collection_errors and not child_errors:
            target = WorkflowStatus.DONE.value
        elif successful:
            target = WorkflowStatus.PARTIAL_FAILED.value
        else:
            target = WorkflowStatus.FAILED.value
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow and workflow.status != target:
            self._checkpoint(workflow_id, phase=target, next_item_id="")
            self.workflow_store.transition(
                workflow_id, target,
                error=(None if target == WorkflowStatus.DONE.value else {
                    "code": "no_successful_transcription" if not successful else "partial_failure",
                    "message": "workflow completed with failed or skipped items",
                }),
            )
        return target

    def run(self, workflow_id: str, cancel_event: threading.Event) -> str:
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            return "missing"
        if workflow.cancel_requested or cancel_event.is_set():
            self._finish_cancel(workflow_id)
            # A running child task cooperatively reaches its own safe point.
            # Keep the parent worker polling while the persisted state is
            # ``cancelling``; otherwise it can remain there indefinitely.
            current = self.workflow_store.get_workflow(workflow_id)
            return current.status if current else "missing"
        if workflow.status == WorkflowStatus.INTERRUPTED.value:
            return WorkflowStatus.INTERRUPTED.value
        if workflow.status == WorkflowStatus.PENDING.value:
            manifest = self.workflow_store.get_manifest_items(workflow_id)
            checkpoint = dict(workflow.checkpoint or {})
            resume_from = checkpoint.get("interrupted_from") or checkpoint.get("phase")
            needs_collection_resume = resume_from in {
                WorkflowStatus.COLLECTING.value,
                WorkflowStatus.DOWNLOADING.value,
            }
            if not manifest or checkpoint.get("retry_collection") or needs_collection_resume:
                if manifest and needs_collection_resume:
                    self._prepare_collection_resume(workflow)
                    workflow = self.workflow_store.get_workflow(workflow_id) or workflow
                if not self._collect(workflow, cancel_event):
                    current = self.workflow_store.get_workflow(workflow_id)
                    return current.status if current else "missing"
            self._dispatch(self.workflow_store.get_workflow(workflow_id), cancel_event)
        elif workflow.status in {WorkflowStatus.COLLECTING.value, WorkflowStatus.DOWNLOADING.value, WorkflowStatus.DISPATCHING.value}:
            # A prior process may have completed collection before crashing;
            # manifest checkpoint decides whether dispatch is safe.
            self._dispatch(workflow, cancel_event)
        elif workflow.status == WorkflowStatus.PROCESSING.value:
            return self.refresh(workflow_id, cancel_event)
        current = self.workflow_store.get_workflow(workflow_id)
        return current.status if current else "missing"

    def retry_failed(self, workflow_id: str) -> bool:
        """Make failed *child* items dispatchable again without redownloading media."""
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None:
            raise KeyError(f"workflow not found: {workflow_id}")
        if workflow.status not in {WorkflowStatus.FAILED.value, WorkflowStatus.PARTIAL_FAILED.value, WorkflowStatus.CANCELLED.value}:
            return False
        changed = False
        collection_retry = False
        reusable_items: dict[str, str] = {}
        for item in self.workflow_store.get_manifest_items(workflow_id):
            if item.status == ManifestItemStatus.DOWNLOADED.value and item.child_status in {
                TaskStatus.FAILED.value, TaskStatus.CANCELLED.value, TaskStatus.INTERRUPTED.value,
            }:
                self.workflow_store.update_manifest_item(
                    workflow_id, item.item_id, child_task_id="", child_status="", retry_count=item.retry_count + 1
                )
                changed = True
            elif item.status in {ManifestItemStatus.FAILED.value, ManifestItemStatus.CANCELLED.value}:
                # Collection-level retries are explicitly re-collected, while
                # all validated media remains in the manifest and is skipped
                # by the production adapter.
                self.workflow_store.update_manifest_item(
                    workflow_id, item.item_id, status=ManifestItemStatus.DISCOVERED.value,
                    error_code="", error_message="", retry_count=item.retry_count + 1,
                )
                changed = True
                collection_retry = True
            elif item.status == ManifestItemStatus.DOWNLOADED.value:
                reusable_items[item.item_id] = item.relative_path
        if changed:
            # Explicit terminal -> pending reset is intentionally concentrated
            # here; retry never silently rewrites collection failures.
            self.workflow_store.requeue_for_retry(workflow_id)
            if collection_retry:
                updated = self.workflow_store.get_workflow(workflow_id)
                checkpoint = dict(updated.checkpoint or {})
                checkpoint["retry_collection"] = True
                # Adapter re-fetches metadata for failed downloads, but these
                # manifest-bound paths make it validate and reuse successful
                # media rather than downloading it again.
                checkpoint["reuse_items"] = reusable_items
                self.workflow_store.update(workflow_id, checkpoint=checkpoint)
        return changed

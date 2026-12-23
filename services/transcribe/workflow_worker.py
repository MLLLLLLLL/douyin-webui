"""Dedicated worker for collection workflows.

It is intentionally independent of ``TranscribeQueueWorker``.  A workflow
turn only collects/dispatches or reads persisted child state, then yields the
thread; it never blocks waiting for a media transcription to finish.
"""

from __future__ import annotations

import queue
import threading
from typing import Optional

from .workflow_models import WorkflowStatus, is_workflow_terminal
from .workflow_runner import WorkflowRunner


class WorkflowWorker:
    def __init__(
        self,
        workflow_store,
        task_store,
        task_worker,
        adapter,
        *,
        queue_size: int = 32,
        poll_interval: float = 1.0,
        runner: Optional[WorkflowRunner] = None,
    ):
        self.workflow_store = workflow_store
        self.task_store = task_store
        self.task_worker = task_worker
        self.runner = runner or WorkflowRunner(workflow_store, task_store, task_worker, adapter)
        self.poll_interval = max(0.05, float(poll_interval))
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(queue_size)))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._timers: set[threading.Timer] = set()
        self._lock = threading.RLock()
        self._queued: set[str] = set()
        self._scheduled: set[str] = set()
        self._current_workflow_id: str | None = None
        self._current_cancel_event: threading.Event | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker_loop, name="transcribe-workflow-worker", daemon=False
            )
            self._thread.start()

    def submit(self, workflow_id: str) -> bool:
        """Queue one workflow. ``False`` is a deterministic queue-full result."""
        with self._lock:
            if self._stop_event.is_set():
                return False
            if workflow_id in self._queued or workflow_id == self._current_workflow_id:
                return True
            try:
                self._queue.put_nowait(workflow_id)
            except queue.Full:
                return False
            self._queued.add(workflow_id)
            return True

    def _schedule_poll(self, workflow_id: str) -> None:
        with self._lock:
            if self._stop_event.is_set() or workflow_id in self._scheduled:
                return
            self._scheduled.add(workflow_id)

        def _requeue() -> None:
            with self._lock:
                self._scheduled.discard(workflow_id)
                for timer in list(self._timers):
                    if not timer.is_alive():
                        self._timers.discard(timer)
            # A bounded queue may still be full when a processing workflow's
            # poll timer fires.  Do not strand that workflow in ``processing``
            # after a transient ``queue.Full``; keep a timer lease and retry
            # once capacity becomes available.
            if not self.submit(workflow_id):
                self._schedule_poll(workflow_id)

        timer = threading.Timer(self.poll_interval, _requeue)
        timer.daemon = True
        with self._lock:
            self._timers.add(timer)
        timer.start()

    def cancel(self, workflow_id: str) -> bool:
        workflow = self.workflow_store.get_workflow(workflow_id)
        if workflow is None or is_workflow_terminal(workflow.status):
            return False
        self.workflow_store.request_cancel(workflow_id)
        with self._lock:
            if workflow_id == self._current_workflow_id and self._current_cancel_event is not None:
                self._current_cancel_event.set()
        # A queued workflow may never be picked up after shutdown; submit is
        # harmless and lets an idle worker persist cancellation immediately.
        self.submit(workflow_id)
        return True

    def resume(self, workflow_id: str) -> bool:
        self.runner.validate_resume(workflow_id)
        self.workflow_store.resume(workflow_id)
        accepted = self.submit(workflow_id)
        if not accepted:
            # Do not leave an apparently runnable pending workflow without a
            # queue lease when the API reports queue-full.
            self.workflow_store.transition(workflow_id, WorkflowStatus.INTERRUPTED.value)
        return accepted

    def abandon(self, workflow_id: str, reason: str = ""):
        return self.workflow_store.abandon(workflow_id, reason)

    def retry_failed(self, workflow_id: str) -> bool:
        changed = self.runner.retry_failed(workflow_id)
        if not changed:
            return False
        accepted = self.submit(workflow_id)
        if not accepted:
            self.workflow_store.transition(workflow_id, WorkflowStatus.INTERRUPTED.value)
        return accepted

    def recover_on_startup(self) -> list[str]:
        """Recover durable workflow records, then queue only safe pending work."""
        pending = self.workflow_store.recover_on_startup()
        for workflow_id in pending:
            self.submit(workflow_id)
        return pending

    def stop(self, timeout: float | None = 10.0) -> None:
        self._stop_event.set()
        with self._lock:
            timers = list(self._timers)
            self._timers.clear()
        for timer in timers:
            timer.cancel()
        with self._lock:
            current_id = self._current_workflow_id
            cancel_event = self._current_cancel_event
        if cancel_event is not None:
            cancel_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        if self._thread and self._thread.is_alive() and current_id:
            workflow = self.workflow_store.get_workflow(current_id)
            if workflow and not is_workflow_terminal(workflow.status):
                try:
                    self.workflow_store.transition(current_id, WorkflowStatus.INTERRUPTED.value)
                except Exception:
                    pass

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                workflow_id = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if workflow_id is None:
                continue
            with self._lock:
                self._queued.discard(workflow_id)
            workflow = self.workflow_store.get_workflow(workflow_id)
            if workflow is None or is_workflow_terminal(workflow.status):
                continue
            cancel_event = threading.Event()
            with self._lock:
                self._current_workflow_id = workflow_id
                self._current_cancel_event = cancel_event
            try:
                status = self.runner.run(workflow_id, cancel_event)
                if status in {
                    WorkflowStatus.PROCESSING.value,
                    WorkflowStatus.CANCELLING.value,
                } and not self._stop_event.is_set():
                    self._schedule_poll(workflow_id)
            except Exception as exc:
                current = self.workflow_store.get_workflow(workflow_id)
                if current and not is_workflow_terminal(current.status):
                    try:
                        self.workflow_store.transition(
                            workflow_id,
                            WorkflowStatus.FAILED.value,
                            error={"code": "workflow_runner_failed", "message": str(exc)[:300]},
                        )
                    except Exception:
                        pass
            finally:
                with self._lock:
                    self._current_workflow_id = None
                    self._current_cancel_event = None

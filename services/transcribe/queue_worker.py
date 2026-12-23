# coding: utf-8
"""音频转写 —— 单 worker 持久化队列与任务调度。

单 worker 串行执行，避免并发加载模型；``cancel`` 为协作式取消。
"""

from __future__ import annotations

import queue
import threading

from . import runner
from .media_tools import _terminate as _terminate_proc
from .models import TaskStatus, is_terminal, InvalidStateTransitionError


class TranscribeQueueWorker:
    """管理一个非 daemon worker 线程与待执行任务队列。"""

    def __init__(self, store):
        self.store = store
        self._queue: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._current_task_id: str | None = None
        self._current_cancel_event: threading.Event | None = None

    def start(self) -> None:
        """启动非 daemon worker 线程（幂等）。"""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker_loop, name="transcribe-worker", daemon=False
            )
            self._thread.start()

    def stop(self, timeout: float | None = 10.0) -> None:
        """设置停止事件，等待当前任务在安全点退出（V2 §4.1）。

        超时仍未退出时：先强杀 store 登记的 ffmpeg 子进程（若有，V2 §15），
        解除管道阻塞让 worker 尽快退出；仍未退出则将当前任务标记为 interrupted。
        """
        self._stop_event.set()
        with self._lock:
            cancel_event = self._current_cancel_event
            task_id = self._current_task_id
        if cancel_event is not None:
            cancel_event.set()
        self._queue.put(None)  # 唤醒可能阻塞在 get 的 worker
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                # 超时仍未退出：强杀当前登记的 ffmpeg 子进程（若有）
                proc = self.store.get_popen()
                if proc is not None:
                    try:
                        _terminate_proc(proc)
                    except Exception:
                        pass
                    # 管道解除阻塞后 worker 应能在短时间内退出
                    self._thread.join(timeout=5.0)
                if self._thread.is_alive() and task_id:
                    # 强杀后仍未退出：将当前任务标记为 interrupted
                    current = self.store.get_task(task_id)
                    if current is not None and not is_terminal(current.status):
                        try:
                            self.store.transition(task_id, TaskStatus.INTERRUPTED.value)
                        except (InvalidStateTransitionError, KeyError):
                            pass

    def submit(self, task_id: str) -> None:
        """将一个任务加入队列。"""
        self._queue.put(task_id)

    def cancel(self, task_id: str) -> bool:
        """请求取消任务；返回是否成功触发（运行中任务设置取消事件）。"""
        with self._lock:
            task = self.store.get_task(task_id)
            if task is None or is_terminal(task.status):
                return False

            if task.status == TaskStatus.PENDING.value:
                # 尚未被 worker 取走：直接标记取消。
                # 若 worker 已取走但尚未流转状态（当前任务一致），同时设置取消事件，
                # 避免竞态下任务最终被误标为 failed 留下误导性 error（V2 §5.3）
                if task_id == self._current_task_id and self._current_cancel_event is not None:
                    self._current_cancel_event.set()
                try:
                    self.store.transition(task_id, TaskStatus.CANCELLING.value)
                    self.store.transition(task_id, TaskStatus.CANCELLED.value)
                except InvalidStateTransitionError:
                    return False
                return True

            # 运行中：设置取消事件，worker 在安全点退出
            if task_id == self._current_task_id and self._current_cancel_event is not None:
                self._current_cancel_event.set()
            try:
                self.store.transition(task_id, TaskStatus.CANCELLING.value)
            except InvalidStateTransitionError:
                return False
            return True

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                task_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task_id is None:
                continue
            task = self.store.get_task(task_id)
            if task is None or is_terminal(task.status):
                continue

            cancel_event = threading.Event()
            with self._lock:
                self._current_task_id = task_id
                self._current_cancel_event = cancel_event
            try:
                runner.run_task(task_id, cancel_event, self.store)
            finally:
                with self._lock:
                    self._current_task_id = None
                    self._current_cancel_event = None
                # worker 退出时注销可能残留的子进程登记（V2 §15）
                self.store.unregister_popen()

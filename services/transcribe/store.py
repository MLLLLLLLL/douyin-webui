# coding: utf-8
"""音频转写 —— 线程安全任务状态机与原子持久化。


- 使用 ``threading.RLock`` 保护内存状态；
- 每次状态转换、错误、完成时间立即持久化；``tasks.json`` 用临时文件 + ``Path.replace`` 原子替换；
- ``pending`` 在重启时重新入队；其他非终态标记 ``interrupted``；
- 删除仅允许终态，且先删任务目录成功后再删元数据。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from loguru import logger

from services.history_db import history_audit_disabled

from .models import (
    TaskStatus,
    TranscribeTask,
    TranscribeError,
    can_transition,
    is_safe_task_id,
    is_terminal,
    safe_task_dir,
    transcribe_root,
    InvalidStateTransitionError,
    TaskNotTerminalError,
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log_transcribe_terminal_operation(task: "TranscribeTask") -> None:
    """任务进入终态时写一条操作日志（与采集/直播同一份历史档案）。

    审计键 ``transcribe:<task_id>`` 配合 operation_logs.audit_key 唯一索引
    保证幂等（存量迁移/重复调用不会产生重复记录）；写入失败只记 debug，
    不影响转写主流程。``DOUYIN_GET_DISABLE_HISTORY_AUDIT=1``（pytest 默认）
    时跳过，避免测试进程污染真实历史库。
    """
    if history_audit_disabled():
        return
    try:
        from services.history_db import HistoryDatabase

        audit_key = f"transcribe:{task.task_id}"
        db = HistoryDatabase()
        if db.operation_exists_by_audit_key(audit_key):
            return
        source = getattr(task, "source", None) or {}
        display = str(source.get("display_name") or "") or task.task_id
        op_id = db.create_operation(
            "transcribe",
            "media",
            display[:200],
            extra={
                "task_id": task.task_id,
                "action": getattr(task, "action", ""),
                "engine": getattr(task, "requested_engine", ""),
                # 工作流子任务的来源只保存稳定 ID；绝不把内部 media
                # 路径、下载目录或云端凭证带入历史审计记录。
                "workflow_id": str(source.get("workflow_id") or ""),
                "manifest_item_id": str(source.get("manifest_item_id") or ""),
            },
            audit_key=audit_key,
        )
        # 耗时按任务 created_at → finished_at 计算；解析失败不阻塞审计
        duration_ms = None
        try:
            created = datetime.fromisoformat(task.created_at)
            finished = datetime.fromisoformat(task.finished_at)
            duration_ms = int((finished - created).total_seconds() * 1000)
        except (ValueError, TypeError):
            pass
        # 历史审计 status 与前端筛选口径对齐：转写内部终态 done 映射为 success，
        # 其余（failed/cancelled/interrupted）原样归档
        audit_status = "success" if task.status == TaskStatus.DONE.value else task.status
        db.finish_operation(
            op_id,
            audit_status,
            total_fetched=0,
            total_new=0,
            duration_ms=duration_ms,
            error_message=str(task.error) if getattr(task, "error", None) else None,
        )
    except Exception:
        logger.debug(f"转写审计写入失败: {getattr(task, 'task_id', '?')}")


# 高频进度字段：最多每秒持久化一次（V2 §5.2）
_PROGRESS_THROTTLE_INTERVAL = 1.0
# 命中以下字段的 update 属于高频进度写入，可节流；其余低频字段立即落盘
_THROTTLED_FIELDS = frozenset({"progress", "stage_progress", "records_count"})


class TranscribeTaskStore:
    """离线转写任务的线程安全存储与状态机。"""

    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root is not None else transcribe_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tasks: dict[str, TranscribeTask] = {}
        # 当前运行的 ffmpeg 子进程（V2 §15：子进程泄漏防护，stop 强杀用）
        self._popen: object | None = None
        # 每个任务上次进度落盘时间（monotonic 秒），用于进度节流（V2 §5.2）
        self._last_progress_save: dict[str, float] = {}
        self.load()

    # ── 持久化 ──────────────────────────────────────────────

    def _file_path(self) -> Path:
        return self.root / "tasks.json"

    def load(self) -> None:
        """从 ``tasks.json`` 读入内存（文件缺失时为空；损坏时备份为 ``.tasks.json.bak`` 再重建）。

        每个条目先做 task_id 安全校验（key 与 payload 内 task_id 必须一致且合法），
        非法条目（被篡改/损坏的状态文件，如 ``../../xxx``）拒绝加载并隔离到
        ``.quarantine/`` 子目录保留现场，不进入内存，杜绝路径穿越。
        """
        path = self._file_path()
        with self._lock:
            self._tasks = {}
            if not path.exists():
                return
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError) as e:
                # tasks.json 损坏：先备份再重建，不静默清空覆盖（保留现场供排查）
                backup = path.with_name(".tasks.json.bak")
                try:
                    path.replace(backup)
                except OSError:
                    pass
                logger.warning(f"tasks.json 损坏，已备份为 .tasks.json.bak: {e}")
                return
            tasks = data.get("tasks", {}) if isinstance(data, dict) else {}
            invalid_entries: dict = {}
            for task_id, item in tasks.items():
                # 安全校验：key 与 payload 内 task_id 必须一致且均为安全名，
                # 否则该条目可能来自被篡改/损坏的状态文件，直接拒绝并隔离
                payload_tid = item.get("task_id") if isinstance(item, dict) else None
                if not is_safe_task_id(task_id) or payload_tid != task_id or not is_safe_task_id(payload_tid):
                    logger.warning(
                        f"load 拒绝非法任务条目并隔离: key={task_id!r} payload.task_id={payload_tid!r}"
                    )
                    invalid_entries[task_id] = item
                    continue
                try:
                    self._tasks[task_id] = TranscribeTask.from_dict(item)
                except Exception:
                    continue
            if invalid_entries:
                self._quarantine_invalid_entries(invalid_entries)

    def _quarantine_invalid_entries(self, entries: dict) -> None:
        """把非法任务条目备份到 ``.quarantine/`` 子目录（保留现场供排查），失败仅记日志。"""
        try:
            qdir = self.root / ".quarantine"
            qdir.mkdir(parents=True, exist_ok=True)
            path = qdir / "invalid_tasks.json"
            data = {"quarantined_at": _now_iso(), "entries": entries}
            tmp = path.with_name(f".invalid_tasks.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False, indent=2))
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(path)
        except OSError as e:
            logger.warning(f"隔离非法任务条目失败: {e}")

    def _save_locked(self) -> None:
        path = self._file_path()
        data = {"tasks": {tid: t.to_dict() for tid, t in self._tasks.items()}}
        # 唯一后缀临时文件 + fsync 后原子替换（V2 §5.2：原子持久化）
        tmp = path.with_name(f".tasks.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False, indent=2))
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def force_save(self) -> None:
        """强制立即落盘（供关键路径使用，绕过进度节流）。"""
        with self._lock:
            self._save_locked()

    # ── 启动恢复 ────────────────────────────────────────────

    def recover_on_startup(self) -> list[str]:
        """启动恢复：``pending`` 返回其 task_id 供重新入队；其余非终态标记 ``interrupted``。"""
        recovered: list[str] = []
        with self._lock:
            for task in list(self._tasks.values()):
                if task.status == TaskStatus.PENDING.value:
                    recovered.append(task.task_id)
                elif not is_terminal(task.status):
                    task.status = TaskStatus.INTERRUPTED.value
                    task.finished_at = _now_iso()
                    task.updated_at = _now_iso()
            self._save_locked()
        return recovered

    # ── 查询 ────────────────────────────────────────────────

    def _list_item(self, task: TranscribeTask) -> dict:
        """列表项不返回完整绝对路径（V2 §6.2）。"""
        data = task.to_dict()
        data.pop("resolved_path", None)
        return data

    def list_tasks(self, limit: int = 50, offset: int = 0) -> dict:
        with self._lock:
            items = sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)
            total = len(items)
            page = items[offset:offset + limit]
            return {"items": [self._list_item(t) for t in page], "total": total}

    def get_task(self, task_id: str) -> Optional[TranscribeTask]:
        with self._lock:
            return self._tasks.get(task_id)

    # ── 写操作 ──────────────────────────────────────────────

    # 默认保留最近的任务条数（V2 §6.4 清理策略）。
    # 在 trim() 调用时读取：可按实例（store.MAX_KEPT_TASKS = n）或子类覆盖，默认不变。
    MAX_KEPT_TASKS = 100

    @staticmethod
    def _is_workflow_task(task: TranscribeTask) -> bool:
        """是否为采集转写工作流的子任务（``source.type == "workflow_manifest"`` 或带 ``workflow_id``）。

        子任务文稿由工作流页持有与展示，生命周期归工作流管理，不参与单媒体任务的自动裁剪
        （``WorkflowStore.delete_workflow`` 不级联删子任务，用户可经任务删除接口手动清理）。
        """
        source = task.source if isinstance(task.source, dict) else {}
        return source.get("type") == "workflow_manifest" or bool(source.get("workflow_id"))

    def trim(self, max_tasks: Optional[int] = None) -> int:
        """自动裁剪（V2 §6.4）：按创建时间保留最近 ``max_tasks`` 条任务。

        裁剪范围仅限**非工作流**的终态任务（done/cancelled/interrupted）；运行中、
        取消中与 failed 任务不参与自动裁剪（避免误删错误现场）；工作流子任务
        （``_is_workflow_task``）既不计数也不会被删除。``max_tasks`` 为 None 时取
        ``self.MAX_KEPT_TASKS``。裁剪元数据前先在锁外同步删除对应任务目录，
        目录删除失败的任务保留记录。
        """
        if max_tasks is None:
            max_tasks = self.MAX_KEPT_TASKS
        with self._lock:
            terminal = [
                t for t in self._tasks.values()
                if is_terminal(t.status)
                and t.status != TaskStatus.FAILED.value
                and not self._is_workflow_task(t)
            ]
            if len(terminal) <= max_tasks:
                return 0
            keep = set(
                t.task_id
                for t in sorted(terminal, key=lambda t: t.created_at, reverse=True)[:max_tasks]
            )
            victims = [t.task_id for t in terminal if t.task_id not in keep]
        # 锁外删除任务目录（缩小持锁范围，避免持锁做长 IO）
        removed: list[str] = []
        for tid in victims:
            if not is_safe_task_id(tid):
                # 双保险：加载/创建均已校验，理论上不可达；防御性跳过避免越界删除
                logger.warning(f"trim 跳过非法任务 ID: {tid!r}")
                continue
            d = self.root / tid
            try:
                if d.exists():
                    shutil.rmtree(d)
                removed.append(tid)
            except OSError:
                logger.warning(f"trim 删除任务目录失败，保留任务记录: {tid}")
        if removed:
            with self._lock:
                for tid in removed:
                    self._tasks.pop(tid, None)
                self._save_locked()
        return len(removed)

    def create_task(self, task: TranscribeTask) -> None:
        if not is_safe_task_id(task.task_id):
            # 与 delete_task 同一校验口径：拒绝绝对路径/``..``/路径分隔符，
            # 防 task_id 逃逸工作根目录（trim/runner/records 均按 root/tid 拼路径）
            logger.warning(f"create_task 拒绝非法任务 ID: {task.task_id!r}")
            raise TranscribeError(f"非法任务 ID: {task.task_id!r}", code="invalid_task_id")
        with self._lock:
            if task.task_id in self._tasks:
                # 不静默覆盖：重复 ID 打 warning 留痕
                logger.warning(f"create_task 发现任务 ID 已存在，覆盖写入: {task.task_id}")
            if not task.created_at:
                task.created_at = _now_iso()
            if not task.updated_at:
                task.updated_at = task.created_at
            self._tasks[task.task_id] = task
            self._save_locked()
        # 自动裁剪：保留最近 MAX_KEPT_TASKS 条终态任务（V2 §6.4）
        self.trim()

    def transition(self, task_id: str, to_status: str) -> TranscribeTask:
        """状态转换，非法流转抛 ``InvalidStateTransitionError``。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"任务不存在: {task_id}")
            if not can_transition(task.status, to_status):
                raise InvalidStateTransitionError(
                    f"非法状态流转: {task.status} -> {to_status}"
                )
            task.status = TaskStatus(to_status).value
            task.updated_at = _now_iso()
            if is_terminal(to_status):
                task.finished_at = _now_iso()
            self._save_locked()
        if is_terminal(to_status):
            # 终态审计：锁外写操作日志，避免延长持锁时间
            _log_transcribe_terminal_operation(task)
        return task

    def ensure_operation_logged(self, task_id: str) -> bool:
        """确保任务终态已写入操作日志（幂等，供启动存量迁移调用）。"""
        task = self._tasks.get(task_id)
        if task is None or not is_terminal(task.status):
            return False
        _log_transcribe_terminal_operation(task)
        return True

    def update(self, task_id: str, **fields) -> None:
        """更新字段；``progress`` 保证单调不减（V2 §14）。

        高频进度字段（progress/stage_progress/records_count）最多每秒落盘一次，
        其余低频字段（exports/resolved_engine/audio_size_bytes 等）立即落盘（V2 §5.2）。
        """
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"任务不存在: {task_id}")
            if "progress" in fields:
                fields["progress"] = max(task.progress, float(fields["progress"]))
            for key, value in fields.items():
                if hasattr(task, key):
                    setattr(task, key, value)
                else:
                    logger.warning(f"update 收到未知字段，已忽略: {key}（task_id={task_id}）")
            task.updated_at = _now_iso()

            has_throttled = bool(set(fields) & _THROTTLED_FIELDS)
            has_immediate = bool(set(fields) - _THROTTLED_FIELDS)
            # 含低频字段（或仅非进度字段）时立即落盘；仅进度字段时按时间节流
            if has_immediate or not has_throttled:
                self._save_locked()
                self._last_progress_save[task_id] = time.monotonic()
                return
            now = time.monotonic()
            if now - self._last_progress_save.get(task_id, 0.0) >= _PROGRESS_THROTTLE_INTERVAL:
                self._save_locked()
                self._last_progress_save[task_id] = now

    def set_error(self, task_id: str, code: str, message: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"任务不存在: {task_id}")
            task.error = {"code": code, "message": message}
            task.updated_at = _now_iso()
            self._save_locked()

    def delete_task(self, task_id: str) -> None:
        """删除任务：仅终态，否则抛 ``TaskNotTerminalError``；先删目录成功后再删元数据。

        任务 ID 必须是安全名（拒绝 ``..`` 穿越与路径分隔符，防目录穿越），
        非法 ID 直接拒绝；任务目录在锁外删除（缩小持锁范围）。
        """
        if not is_safe_task_id(task_id):
            logger.warning(f"delete_task 拒绝非法任务 ID: {task_id!r}")
            return
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            if not is_terminal(task.status):
                raise TaskNotTerminalError(f"任务未完成，无法删除: {task.status}")
        # 锁外删除任务目录；删除失败时异常向上传播，任务记录保留
        task_dir_path = safe_task_dir(self.root, task_id)
        if task_dir_path.exists():
            shutil.rmtree(task_dir_path)
        with self._lock:
            del self._tasks[task_id]
            self._save_locked()

    # ── 子进程登记（V2 §15：子进程泄漏防护） ─────────────────

    def register_popen(self, proc) -> None:
        """登记当前运行的 ffmpeg 子进程；传 ``None`` 表示注销（stop 强杀时使用）。"""
        with self._lock:
            self._popen = proc

    def unregister_popen(self) -> None:
        """注销当前运行的 ffmpeg 子进程。"""
        with self._lock:
            self._popen = None

    def get_popen(self):
        """返回当前登记的 ffmpeg 子进程（无则 ``None``）。"""
        with self._lock:
            return self._popen

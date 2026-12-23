# coding=utf-8
"""采集进度的进程内注册表。

Web 层（总览、采集进度、数据抓取）与采集任务执行方共用这一份状态。
所有读写都必须经过本模块，不要在其他位置另建进度表。

状态条目以下划线开头的键是内部实现细节，对外输出前应剔除。
"""

from __future__ import annotations

import threading
import time

COLLECTION_PROGRESS: dict[str, dict] = {}
_COLLECTION_COUNTER = 0
_COLLECTION_LOCK = threading.RLock()

_PRUNE_THRESHOLD = 50


def progress_id(prefix: str = "col") -> str:
    global _COLLECTION_COUNTER
    with _COLLECTION_LOCK:
        _COLLECTION_COUNTER += 1
        return f"{prefix}_{int(time.time())}_{_COLLECTION_COUNTER}"


def register(cid: str, kind: str, target: str, total_items: int = 0) -> None:
    with _COLLECTION_LOCK:
        COLLECTION_PROGRESS[cid] = {
            "id": cid,
            "type": kind,
            "target": target,
            "status": "running",
            "progress": 0,
            "message": "正在启动...",
            "items_found": 0,
            "items_downloaded": 0,
            "bytes_downloaded": 0,
            "total_items": total_items,
            "current_item": "",
            "start_time": time.time(),
            "elapsed_sec": 0.0,
            "speed_bps": 0.0,
            "_completed_item_ids": set(),
            "_file_transfer_bytes": {},
            "_speed_samples": [],
            "_transfer_started_at": 0.0,
            "cancel_requested": False,
        }


def update(cid: str, **kw) -> None:
    with _COLLECTION_LOCK:
        entry = COLLECTION_PROGRESS.get(cid)
        if entry is None:
            return
        was_running = entry.get("status") == "running"
        entry.update(kw)
        now = time.time()
        # 已完成/出错的任务冻结耗时，不再重算。
        if entry.get("status") in ("completed", "error", "cancelled", "partial_failed") and was_running:
            entry["elapsed_sec"] = round(now - entry.get("start_time", now), 1)
            entry["_elapsed_frozen"] = True
        elif not entry.get("_elapsed_frozen"):
            entry["elapsed_sec"] = round(now - entry.get("start_time", now), 1)


def record_transfer_bytes(entry: dict, transfer_id: str, bytes_written: int) -> None:
    """Accumulate a file's current byte count into a collection total."""
    try:
        current = max(0, int(bytes_written))
    except (TypeError, ValueError):
        return
    transfers = entry["_file_transfer_bytes"]
    previous = int(transfers.get(transfer_id, 0))
    if current < previous:
        # A retry starts a fresh transfer.  Do not turn the total backwards.
        previous = 0
    delta = current - previous
    transfers[transfer_id] = current
    if delta <= 0:
        return

    now = time.time()
    entry["bytes_downloaded"] = int(entry.get("bytes_downloaded", 0)) + delta
    if not entry.get("_transfer_started_at"):
        entry["_transfer_started_at"] = now
    samples = entry["_speed_samples"]
    samples.append((now, entry["bytes_downloaded"]))
    cutoff = now - 8.0
    entry["_speed_samples"] = samples = [sample for sample in samples if sample[0] >= cutoff]
    if len(samples) >= 2 and samples[-1][0] > samples[0][0]:
        entry["speed_bps"] = round((samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0]), 0)
    else:
        entry["speed_bps"] = round(entry["bytes_downloaded"] / max(now - entry["_transfer_started_at"], 0.05), 0)


def progress_listener(cid: str, event_hook=None):
    """Create a context-local listener for one single/user/search/batch run."""
    def _on_event(event: dict) -> None:
        scope = event.get("scope")
        stage = event.get("stage")
        with _COLLECTION_LOCK:
            entry = COLLECTION_PROGRESS.get(cid)
            if entry is None or entry.get("status") != "running":
                return

            if scope == "item":
                item_id = str(event.get("item_id") or event.get("title") or "")
                label = str(event.get("title") or item_id or "")
                if stage == "start":
                    entry["current_item"] = label
                    entry["message"] = f"正在采集：{label}" if label else "正在采集作品..."
                    entry["progress"] = max(int(entry.get("progress", 0)), 2)
                elif stage in {"done", "skipped"}:
                    completed = entry["_completed_item_ids"]
                    completed.add(item_id or f"event-{len(completed) + 1}")
                    count = len(completed)
                    entry["items_found"] = max(int(entry.get("items_found", 0)), count)
                    entry["items_downloaded"] = max(int(entry.get("items_downloaded", 0)), count)
                    total = int(entry.get("total_items", 0) or 0)
                    if total:
                        entry["progress"] = max(int(entry.get("progress", 0)), min(100, round(count * 100 / total)))
                    entry["message"] = f"已完成 {count} 项"
            elif scope == "file":
                name = str(event.get("file_name") or "媒体文件")
                if stage == "start":
                    entry["message"] = f"正在下载：{name}"
                elif stage in {"downloading", "done"}:
                    transfer_id = str(event.get("transfer_id") or name)
                    record_transfer_bytes(entry, transfer_id, event.get("bytes_written", 0))
                    entry["message"] = f"正在下载：{name}"
                    entry["progress"] = max(int(entry.get("progress", 0)), 2)
            elif scope == "task":
                total = event.get("total")
                current = event.get("current")
                if isinstance(total, int) and total >= 0:
                    entry["total_items"] = total
                if isinstance(current, int) and current >= 0:
                    entry["items_found"] = max(int(entry.get("items_found", 0)), current)
                    if entry.get("total_items"):
                        entry["progress"] = max(
                            int(entry.get("progress", 0)),
                            min(100, round(current * 100 / entry["total_items"])),
                        )
            entry["elapsed_sec"] = round(time.time() - entry.get("start_time", time.time()), 1)

        if event_hook is not None:
            try:
                event_hook(event)
            except Exception:
                # A log sink must not interrupt an active collection.
                pass

    return _on_event


def cancel_requested(cid: str) -> bool:
    with _COLLECTION_LOCK:
        return bool(COLLECTION_PROGRESS.get(cid, {}).get("cancel_requested", False))


def run_with_progress(cid: str, operation, event_hook=None):
    """Run synchronous collection work with a listener bound to its thread."""
    from utils.progress import bind_progress_listener
    with bind_progress_listener(progress_listener(cid, event_hook=event_hook)):
        return operation()


def prune() -> None:
    with _COLLECTION_LOCK:
        if len(COLLECTION_PROGRESS) <= _PRUNE_THRESHOLD * 2:
            return
        sorted_items = sorted(
            COLLECTION_PROGRESS.items(),
            key=lambda kv: kv[1].get("start_time", 0),
            reverse=True,
        )
        for k, _ in sorted_items[_PRUNE_THRESHOLD:]:
            # 只剪除终态条目，运行中的采集记录保留，避免进度丢失
            if COLLECTION_PROGRESS[k].get("status") in ("completed", "error", "cancelled", "partial_failed"):
                COLLECTION_PROGRESS.pop(k, None)


def snapshot() -> list[dict]:
    """返回对外可见的进度条目副本（剔除内部键并重算耗时），按开始时间倒序。"""
    prune()
    now = time.time()
    items = []
    with _COLLECTION_LOCK:
        for entry in COLLECTION_PROGRESS.values():
            view = dict(entry)
            if not view.get("_elapsed_frozen"):
                view["elapsed_sec"] = round(now - view.get("start_time", now), 1)
            for key in list(view):
                if key.startswith("_"):
                    view.pop(key, None)
            items.append(view)
    items.sort(key=lambda x: x.get("start_time", 0), reverse=True)
    return items


def remove(cid: str) -> bool:
    """删除一条终态进度记录；运行中的记录拒绝删除，返回是否已删除。

    删除运行中的记录会让取消标志与进度更新静默失效，后台任务却继续跑。
    """
    with _COLLECTION_LOCK:
        entry = COLLECTION_PROGRESS.get(cid)
        if entry is not None and entry.get("status") == "running":
            return False
        COLLECTION_PROGRESS.pop(cid, None)
        return True


def request_cancel(cid: str) -> tuple[bool, str]:
    """置取消标志，由采集循环检查后停止。返回 (是否成功, 提示语)。"""
    with _COLLECTION_LOCK:
        entry = COLLECTION_PROGRESS.get(cid)
        if entry is None:
            return False, "任务不存在"
        if entry.get("status") != "running":
            return False, "任务已结束"
        entry["cancel_requested"] = True
        entry["message"] = "正在取消..."
        return True, "已请求取消"


def clear() -> None:
    """清空进度表（测试隔离用）。"""
    with _COLLECTION_LOCK:
        COLLECTION_PROGRESS.clear()

# coding=utf-8
"""直播日志的落盘句柄管理。

按 log_path 复用文件句柄、per-path 写锁、按写入量触发轮转。
只处理「给定路径的写入与轮转」，不感知 monitor 注册表；日志目录配置
与导出命名留在 ``dy_live.server``，避免两处互相依赖。

持久性权衡：普通消息的缓冲句柄在进程被杀时可能丢失未 flush 尾部；
语音识别记录逐条 flush，避免删除云端音频时文字仍只在 Python 缓冲中。
读取路径（导出/分页/transcript）读前均 flush，正常 finalize 亦 flush，
等价于逐条落盘。
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import time
from pathlib import Path

from dy_live import monitor_registry as registry
from dy_live.log_format import (
    cursor_key as _cursor_key,
    ensure_record_identity,
    log_cursor as _log_cursor,
    log_segments,
    normalize_log_record,
    record_key as _record_key,
)
from dy_live.transcript_writers import is_transcript_record

# —— 日志轮转配置（可用环境变量覆盖，便于测试与部署调整）——
_ROTATE_MAX_BYTES = int(os.environ.get("DOUYIN_LIVE_LOG_ROTATE_MB", "10")) * 1024 * 1024
# 每累计写入这么多字节触发一次轮转检查（缓冲未 flush 时 stat 不可靠，用写入计数近似）
_ROTATE_CHECK_BYTES = 64 * 1024

_log_handles: dict[str, object] = {}          # str(log_path) -> open file handle
_log_handles_guard = threading.Lock()          # 保护 _log_handles 字典
_log_path_locks: dict[str, threading.Lock] = {}  # per-path 写锁
_log_write_counters: dict[str, int] = {}


def get_handle(log_path: Path):
    """返回缓存的文件句柄；首次访问时打开（父目录自动创建）。"""
    key = str(log_path)
    with _log_handles_guard:
        handle = _log_handles.get(key)
        if handle is None or handle.closed:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handle = log_path.open("a", encoding="utf-8")
            _log_handles[key] = handle
        if key not in _log_path_locks:
            _log_path_locks[key] = threading.Lock()
        path_lock = _log_path_locks[key]
    return handle, path_lock


def append_record(log_path: Path, record: dict) -> None:
    """Append one durable record via a cached per-monitor handle.

    不再持全局锁逐条 open/close：句柄按 log_path 复用，
    写锁 per-path，多个监控并行写互不拖累。
    若句柄在拿锁前被 finalize 关闭，重开重试一次，避免向已关闭句柄写。
    按累计写入字节触发轮转检查（缓冲未 flush 时 stat 不可靠，故用计数器）。
    """
    handle, path_lock = get_handle(log_path)
    with path_lock:
        if handle.closed:
            # finalize 竞态：句柄已被 close_handle 关闭，重开后再写
            handle, _ = get_handle(log_path)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        handle.write(line)
        if is_transcript_record(record):
            handle.flush()
        key = str(log_path)
        with _log_handles_guard:
            written = _log_write_counters.get(key, 0) + len(line)
            _log_write_counters[key] = written
        if written >= _ROTATE_CHECK_BYTES:
            with _log_handles_guard:
                _log_write_counters.pop(key, None)  # 检查后将由文件真实大小接管
            _maybe_rotate(log_path, handle)


def _maybe_rotate(log_path: Path, handle) -> None:
    """活跃 JSONL 按大小（默认 10MiB）或跨天轮转。

    调用方必须已持有该 log_path 的写锁。轮转顺序（防句柄缓存中毒）：
      close 旧句柄 → guard 内原子完成 [移除旧缓存 → rename 归档 → 重新 open 新文件 → 放回缓存]，
    锁条目保留不 pop（避免并发写者拿到孤儿锁造成 dual-writer）。
    任何并发 ``get_handle`` 要么在轮转前拿到旧句柄（写时发现 closed 重开），
    要么在轮转后拿到指向新文件的句柄 —— 不存在指向归档的缓存窗口。
    """
    try:
        if not log_path.exists():
            return
        # 检查前 flush：保证 stat 读到真实大小（TextIOWrapper 缓冲可能未落盘）
        try:
            handle.flush()
        except (OSError, ValueError):
            pass
        st = log_path.stat()
        today = datetime.datetime.now().strftime("%Y%m%d")
        mtime_day = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y%m%d")
        if st.st_size < _ROTATE_MAX_BYTES and mtime_day == today:
            return
        # 归档：live_{id}_{mid}.jsonl -> live_{id}_{mid}.jsonl.<时间戳>
        # 同秒多次轮转时后缀可能碰撞（FileExistsError 会被静默吞掉导致轮转失效），
        # 循环生成直到名字唯一
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        archive = log_path.with_name(f"{log_path.name}.{stamp}")
        while archive.exists():
            archive = log_path.with_name(f"{log_path.name}.{stamp}.{time.time_ns() % 1000}")
        with _log_handles_guard:
            # close 与 pop/rename/open 必须在同一 guard 内原子完成：
            # 否则 close 到 pop 之间的窗口，并发 get_handle 会把新句柄缓存到
            # rename 前的旧路径，导致缓存指向归档段
            try:
                handle.close()
            except (OSError, ValueError):
                pass
            _log_handles.pop(str(log_path), None)  # 先移除旧缓存，杜绝指向归档的窗口
            log_path.rename(archive)               # Windows：须在句柄关闭后 rename
            new_handle = log_path.open("a", encoding="utf-8")
            _log_handles[str(log_path)] = new_handle  # 立即放回指向新文件的句柄
        # 注意：不 pop _log_path_locks —— 锁对象由所有写者共用，pop 会产生孤儿锁
    except OSError:
        pass  # 轮转失败不阻塞写入，下一轮再试


def flush_handle(log_path: Path | None = None) -> None:
    """Flush 全部（或指定）缓存句柄，确保读取方（导出/分页/transcript）看到完整落盘数据。"""
    with _log_handles_guard:
        keys = list(_log_handles.keys()) if log_path is None else [str(log_path)]
        targets = [(k, _log_handles[k]) for k in keys if k in _log_handles and not _log_handles[k].closed]
    for key, handle in targets:
        with _log_path_locks.get(key, threading.Lock()):
            try:
                if not handle.closed:
                    handle.flush()
            except (OSError, ValueError):
                pass


def is_open(log_path: Path) -> bool:
    """该路径当前是否仍被句柄缓存引用（活跃监控正在写入）。"""
    with _log_handles_guard:
        return str(log_path) in _log_handles


def detach_handle(log_path: Path, handle) -> None:
    """在调用方已持有该路径写锁时，原子地移除并关闭句柄。

    Windows 上文件被句柄占用时无法 rename/replace；手动精转需要在持有写锁的
    情况下释放句柄，替换完成后由后续写入自动重开。
    """
    with _log_handles_guard:
        handle = _log_handles.pop(str(log_path), handle)
        handle.close()


def close_handle(log_path: Path) -> None:
    """finalize 时统一 flush+close 并移除缓存条目。"""
    key = str(log_path)
    with _log_handles_guard:
        handle = _log_handles.pop(key, None)
    if handle is not None and not handle.closed:
        with _log_path_locks.get(key, threading.Lock()):
            try:
                handle.flush()
            except (OSError, ValueError):
                pass
            try:
                handle.close()
            except (OSError, ValueError):
                pass
    with _log_handles_guard:
        _log_path_locks.pop(key, None)
        _log_write_counters.pop(key, None)


def iter_persisted_monitor_logs(monitor_id: str | None = None, log_path: str | Path | None = None):
    """Yield every durable log record for CSV export without buffering the file."""
    import json

    if log_path:
        log_paths = [Path(log_path)]
    elif monitor_id:
        with registry.lock:
            info = registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id)
            log_paths = [Path(info["log_path"])] if info and info.get("log_path") else []
    else:
        candidates = registry.logs_dir.glob("*.jsonl*") if registry.logs_dir.is_dir() else []
        log_paths = sorted({Path(str(path).split(".jsonl", 1)[0] + ".jsonl") for path in candidates})

    flush_handle()  # P1-1:先落盘缓存句柄,导出/读取方才能看到完整数据
    for log_path in log_paths:
        # P1-5:展开主文件 + 轮转归档段(旧→新);全量路径已含归档,避免重复读主文件
        segments = log_segments(log_path)
        for segment in segments:
            try:
                with segment.open("r", encoding="utf-8") as handle:
                    for raw_line in handle:
                        try:
                            record = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(record, dict):
                            yield record
            except OSError:
                continue


def _resolve_history_paths(monitor_id: str) -> list[Path]:
    """历史回放路径解析:活跃监控用注册表 log_path;已停止场次取主文件(归档段由
    _log_segments 展开,避免双读),主文件缺失时退而归档段列表(段自身展开仅映射自身)。"""
    if not registry.is_safe_monitor_id(monitor_id):
        return []
    with registry.lock:
        info = registry.monitors.get(monitor_id)
        registry_path = Path(info["log_path"]) if info and info.get("log_path") else None
    if registry_path is not None:
        return [registry_path]
    if not registry.logs_dir.is_dir():
        return []
    main_files = [
        p for p in sorted(registry.logs_dir.glob(f"live_*_{monitor_id}.jsonl"))
        if p.is_file()
    ]
    if main_files:
        return main_files
    return [
        p for p in sorted(registry.logs_dir.glob(f"live_*_{monitor_id}.jsonl.*"))
        if p.is_file() and not p.name.endswith(".tmp")
    ]


def _read_historical_logs(log_paths: list[Path], limit: int, before: str | None, predicate=None) -> tuple[list[dict], bool]:
    """Read one chronological page of older records from append-only JSONL logs.

    before 为空(None/"")表示取最新一页;非空但无法解析的游标返回空页。
    predicate 可选,对每条解析出的记录做过滤(如动作类型/关键词)。
    """
    import json

    before_key = _cursor_key(before)
    if before and before_key is None:
        return [], False

    records: list[dict] = []
    flush_handle()  # P1-1:先落盘缓存句柄,读取方才能看到完整数据
    for log_path in log_paths:
        # P1-5:展开主文件 + 轮转归档段(旧→新)
        for segment in log_segments(log_path):
            if not segment.is_file():
                continue
            try:
                with segment.open("r", encoding="utf-8") as handle:
                    for raw_line in handle:
                        try:
                            record = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(record, dict):
                            continue
                        record = ensure_record_identity(record)
                        if before_key is not None and _record_key(record) >= before_key:
                            continue
                        if predicate is not None and not predicate(record):
                            continue
                        record.update(normalize_log_record(record))
                        record["cursor"] = _log_cursor(record)
                        records.append(record)
            except OSError:
                continue

    records.sort(key=_record_key)
    has_more = len(records) > limit
    return records[-limit:], has_more

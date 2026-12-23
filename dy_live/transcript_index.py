# coding=utf-8
"""直播转写记录的读取与缓存。

负责把一场直播的转写记录按「实时内存记录 → 已落盘 JSONL → 合并产物」的顺序取回，
并缓存每场的文件签名，避免重复解析。状态经 ``monitor_registry`` 读取。
"""

from __future__ import annotations

import datetime
import threading
from pathlib import Path

from dy_live import monitor_registry as registry
from dy_live.log_format import cursor_key as _cursor_key, log_segments as _log_segments
from dy_live.log_store import (
    _resolve_history_paths,
    flush_handle as _flush_log_handle,
    iter_persisted_monitor_logs,
)
from dy_live.transcript_writers import is_transcript_record

_TRANSCRIPT_CACHE_MAX_MONITORS = 64
_transcript_file_cache: dict[str, dict[str, dict]] = {}
_transcript_file_cache_lock = threading.Lock()


def collect_transcript_records(monitor_id: str) -> list[dict]:
    """收集监控当前全部语音转写记录（JSONL 落盘 + 内存 buffer 合并去重）。

    用于实时导出：只含真正的识别文本（带 start_offset 的记录），
    剔除「转写引擎已就绪」等语音链路状态消息。
    """
    with registry.lock:
        info = registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id)
        if info is None:
            raise ValueError("监控不存在或已结束")
        log_buffer = list(info.get("log_buffer", []))

    records: list[dict] = []
    seen: set[str] = set()

    def _pick(item: dict) -> None:
        if not isinstance(item, dict):
            return
        if not is_transcript_record(item):
            return
        if not str(item.get("message_content", "")).strip():
            return
        entry_key = str(item.get("entry_id") or f"{item.get('timestamp')}|{item.get('message_content')}")
        if entry_key in seen:
            return
        seen.add(entry_key)
        records.append({**item, "start_offset": float(item["start_offset"])})

    for record in iter_persisted_monitor_logs(monitor_id=monitor_id):
        _pick(record)
    for item in log_buffer:
        _pick(item)
    records.sort(key=lambda r: (float(r["start_offset"]), str(r.get("timestamp", ""))))
    return records


def _read_cached_transcript_records(monitor_id: str) -> list[dict]:
    """Read persisted voice records incrementally by file offset.

    Rotated segments are immutable and are reused from the cache.  The active
    JSONL is read only from the previous byte offset; a replacement/truncation
    (used by final merge) invalidates that file entry automatically.
    """
    import json

    # _resolve_history_paths is defined below this function but is available
    # by the time the module serves requests.
    base_paths = _resolve_history_paths(monitor_id)
    paths: list[Path] = []
    seen_paths: set[str] = set()
    for base_path in base_paths:
        for segment in _log_segments(base_path):
            key = str(segment)
            if key not in seen_paths:
                seen_paths.add(key)
                paths.append(segment)

    _flush_log_handle()
    with _transcript_file_cache_lock:
        monitor_cache = _transcript_file_cache.setdefault(monitor_id, {})
        refreshed: dict[str, dict] = {}
        records: list[dict] = []
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            key = str(path)
            previous = monitor_cache.get(key)
            same_file = bool(
                previous
                and previous.get("inode") == getattr(stat, "st_ino", 0)
                and stat.st_size >= int(previous.get("size", 0))
            )
            if same_file:
                state = {
                    "inode": getattr(stat, "st_ino", 0),
                    "size": int(previous.get("size", 0)),
                    "offset": int(previous.get("offset", 0)),
                    "records": list(previous.get("records", [])),
                }
                if stat.st_size > state["size"]:
                    try:
                        with path.open("r", encoding="utf-8") as handle:
                            handle.seek(state["offset"])
                            for raw_line in handle:
                                try:
                                    record = json.loads(raw_line)
                                except json.JSONDecodeError:
                                    continue
                                if isinstance(record, dict) and record.get("message_action") == "语音":
                                    state["records"].append(record)
                            state["offset"] = handle.tell()
                            state["size"] = int(stat.st_size)
                    except (OSError, ValueError):
                        state = None
                if state is not None:
                    refreshed[key] = state
                    records.extend(state["records"])
                    continue

            state = {
                "inode": getattr(stat, "st_ino", 0),
                "size": int(stat.st_size),
                "offset": 0,
                "records": [],
            }
            try:
                with path.open("r", encoding="utf-8") as handle:
                    for raw_line in handle:
                        try:
                            record = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(record, dict) and record.get("message_action") == "语音":
                            state["records"].append(record)
                    state["offset"] = handle.tell()
            except OSError:
                continue
            refreshed[key] = state
            records.extend(state["records"])

        _transcript_file_cache[monitor_id] = refreshed
        while len(_transcript_file_cache) > _TRANSCRIPT_CACHE_MAX_MONITORS:
            oldest = next(iter(_transcript_file_cache))
            if oldest == monitor_id and len(_transcript_file_cache) > 1:
                oldest = next(iter(list(_transcript_file_cache)[1:]))
            del _transcript_file_cache[oldest]
        return records


def get_transcript(
    monitor_id: str,
    after: float = 0,
    cursor: str | None = None,
    update_cursor: str | None = None,
    limit: int | None = None,
) -> dict:
    """返回指定监控的语音转写片段。

    P1-2:数据源从「仅内存 log_buffer」扩展为「JSONL 增量索引 + buffer 合并」——
    首次读取落盘历史,后续按文件偏移读取新增尾部,再用内存 buffer 补充未落盘尾部,
    按 entry_id 去重、时间戳和 entry_id 排序。新客户端传 ``cursor`` 以避免
    秒级 timestamp 相同的记录遗漏；``after`` 保留给旧客户端兼容。

    精转会原地更新粗转记录，无法通过普通 ``cursor`` 检出。因此支持独立的
    ``update_cursor``，将改写后的记录放在 ``updates`` 中返回；客户端按
    ``entry_id`` 替换已显示的粗转文本即可。``limit`` 用于限制单次响应，
    由 API 默认收敛到 200 条，避免首屏一次性渲染整场直播。
    """
    records: list[dict] = []
    updates: list[dict] = []
    seen: set[str] = set()
    update_seen: set[tuple[str, str]] = set()
    with registry.lock:
        info = registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id)
        if info is None:
            return {
                "monitor_id": monitor_id,
                "records": [],
                "updates": [],
                "latest_ts": 0,
                "next_cursor": "",
                "next_update_cursor": update_cursor or "",
                "has_more": False,
                "updates_have_more": False,
                "page_size": limit,
                "status": "not_found",
            }
        log_buffer = info.get("log_buffer", [])
        live = info.get("live_obj")
        finalized_status = info.get("transcribe_status", "done")
        finalized_diag = dict(info.get("asr_diag") or {})

    cursor_key = _cursor_key(cursor)
    update_cursor_key = _cursor_key(update_cursor)

    def _to_api_record(item: dict, entry_key: str) -> dict:
        ts_raw = str(item.get("timestamp", ""))
        return {
            "timestamp": ts_raw,
            "entry_id": entry_key,
            "cursor": f"{ts_raw}|{entry_key}",
            "text": str(item.get("message_content", "")).strip(),
            "draft": item.get("draft_flag", True),
            "confidence": item.get("confidence", 0),
        }

    def _pick(item: dict) -> None:
        if not isinstance(item, dict):
            return
        if item.get("message_action") != "语音":
            return
        ts_raw = item.get("timestamp", "")
        try:
            ts = datetime.datetime.fromisoformat(str(ts_raw)).timestamp()
        except Exception:
            ts = 0
        entry_key = str(item.get("entry_id") or f"{ts_raw}|{item.get('message_content')}")
        if entry_key in seen:
            return
        api_record = _to_api_record(item, entry_key)
        updated_at = str(item.get("updated_at", ""))
        if update_cursor is not None and updated_at:
            update_key = (updated_at, entry_key)
            if (update_cursor_key is None or update_key > update_cursor_key) and update_key not in update_seen:
                update_seen.add(update_key)
                updates.append({
                    **api_record,
                    "updated_at": updated_at,
                    "update_cursor": f"{updated_at}|{entry_key}",
                })

        record_key = (str(ts_raw), entry_key)
        if cursor:
            if cursor_key is not None and record_key <= cursor_key:
                return
        elif ts <= after:
            return
        seen.add(entry_key)
        records.append(api_record)

    # 1) JSONL 增量索引:首次读取全量,后续只读取新增字节
    for record in _read_cached_transcript_records(monitor_id):
        _pick(record)
    # 2) 内存 buffer 补充未落盘尾部(去重)
    for item in log_buffer:
        _pick(item)
    # 按时间戳排序
    records.sort(key=lambda r: (r["timestamp"], r["entry_id"]))
    updates.sort(key=lambda r: (r["updated_at"], r["entry_id"]))
    page_size = None
    records_has_more = False
    updates_have_more = False
    if limit is not None:
        page_size = max(1, min(int(limit), 500))
        records_has_more = len(records) > page_size
        updates_have_more = len(updates) > page_size
        records = records[:page_size]
        updates = updates[:page_size]
    latest_ts = 0.0
    if records:
        try:
            latest_ts = datetime.datetime.fromisoformat(records[-1]["timestamp"]).timestamp()
        except Exception:
            latest_ts = 0
    return {
        "monitor_id": monitor_id,
        "records": records,
        "updates": updates,
        "latest_ts": latest_ts,
        "next_cursor": records[-1]["cursor"] if records else (cursor or ""),
        "next_update_cursor": updates[-1]["update_cursor"] if updates else (update_cursor or ""),
        "has_more": records_has_more,
        "updates_have_more": updates_have_more,
        "page_size": page_size,
        "status": getattr(live, "_transcribe_status", finalized_status if live is None else "idle"),
        "diag": live._asr_snapshot() if live is not None else finalized_diag,
        "chunk_count": getattr(getattr(live, "_pipeline", None), "processed_count", 0) or 0,
    }


def _remember_transcript_files(monitor_id: str, files: list[str]) -> None:
    with registry.lock:
        registry.completed_transcript_files[monitor_id] = list(files)


def get_transcript_file(monitor_id: str, fmt: str = "txt") -> str:
    """Return one generated transcript file for download, if available."""
    normalized_fmt = (fmt or "txt").lower().lstrip(".")
    if normalized_fmt not in {"txt", "md", "srt"}:
        raise ValueError("文稿格式仅支持 txt、md 或 srt")
    expected_name = f"transcript.{normalized_fmt}"
    with registry.lock:
        info = registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id) or {}
        files = list(getattr(info.get("live_obj"), "_transcript_files", []) or [])
        files.extend(info.get("transcript_files") or [])
        files.extend(registry.completed_transcript_files.get(monitor_id, []))
    for file_path in files:
        path = Path(file_path)
        if path.name == expected_name and path.is_file():
            return str(path)
    return ""

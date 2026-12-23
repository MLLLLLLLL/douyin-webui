# coding=utf-8
"""直播场次的历史回放查询。

按场次列出可回放的日志会话，并按时间游标分页读取记录（弹幕/语音/商品）。
路径解析与流式读取复用 ``dy_live.log_store``。
"""

from __future__ import annotations

import json
from pathlib import Path

from dy_live import monitor_registry as registry
from dy_live.log_format import (
    ensure_record_identity,
    log_cursor as _log_cursor,
    log_segments as _log_segments,
    normalize_log_record,
    parse_live_start as _parse_live_start,
)
from dy_live.log_store import (
    _read_historical_logs,
    flush_handle as _flush_log_handle,
    _resolve_history_paths,
)
from dy_live.session_meta import read_session_meta as _read_session_meta

_HISTORY_KINDS = {"all", "chat", "transcript", "product"}


def _first_record_timestamp(segments: list[Path]) -> str:
    """返回按时间顺序(旧→新)给出的日志段中,第一条可解析且带 timestamp 记录的时间。

    仅用于 meta 缺失 captured_at 的老场次:命中即返回,绝不整段扫描,
    保证 list_history_sessions 面对数百 MB 的 JSONL 仍是毫秒级。
    """
    for segment in segments:
        try:
            with segment.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    candidate = str(record.get("timestamp") or "") if isinstance(record, dict) else ""
                    if candidate:
                        return candidate
        except OSError:
            continue
    return ""


def list_history_sessions(query: str = "") -> list[dict]:
    """扫描 live_logs 目录,按 monitor_id 聚合历史场次(含进行中),按开始时间降序。

    开始时间优先取 meta 的 ``captured_at``(老文件兼容 ``started_at``),否则只解析
    最旧日志段的首条有效记录,不做全量行数统计,保持列表毫秒级;
    ``.jsonl.tmp`` 临时残留不参与聚合。
    """
    sessions: dict[str, dict] = {}
    if not registry.logs_dir.is_dir():
        return []
    for path in registry.logs_dir.glob("live_*.jsonl*"):
        if not path.is_file() or path.name.endswith(".tmp"):
            continue
        stem = path.name[len("live_"):]
        stem = stem.split(".jsonl", 1)[0]  # 去掉 .jsonl 及归档后缀
        room, _, mid = stem.rpartition("_")
        if not room or not mid:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        info = sessions.setdefault(mid, {
            "monitor_id": mid,
            "room_name": room,
            "file_count": 0,
            "total_bytes": 0,
            "first_ts": "",
            "last_active": 0.0,
            "active": False,
            "transcript_ready": False,
        })
        info["file_count"] += 1
        info["total_bytes"] += stat.st_size
        info["last_active"] = max(info["last_active"], stat.st_mtime)

    with registry.lock:
        active_ids = set(registry.monitors.keys())
        finalized_files = {
            mid: list((info.get("transcript_files") or []))
            for mid, info in registry.finalized_states.items()
        }
        active_files = {
            mid: list(getattr(info.get("live_obj"), "_transcript_files", []) or [])
            for mid, info in registry.monitors.items()
        }
        completed_files = {
            mid: list(files) for mid, files in registry.completed_transcript_files.items()
        }
    for mid, info in sessions.items():
        info["active"] = mid in active_ids
        info["transcript_ready"] = bool(
            active_files.get(mid) or finalized_files.get(mid) or completed_files.get(mid)
        )
        meta = _read_session_meta(mid, info["room_name"])
        info.update(meta)
        main = registry.logs_dir / f"live_{info['room_name']}_{mid}.jsonl"
        # Rotating the main log must not change the session start displayed in
        # history.  _update_session_meta persists the first sighting as
        # ``captured_at`` (older meta files may still carry ``started_at``);
        # without either, take the first valid record of the oldest segment and
        # stop immediately instead of parsing every line of every segment.
        first_ts = str(meta.get("captured_at") or meta.get("started_at") or "")
        if not first_ts:
            first_ts = _first_record_timestamp(_log_segments(main))
        info["first_ts"] = first_ts
    needle = (query or "").strip().lower()
    values = list(sessions.values())
    if needle:
        search_fields = (
            "room_name", "anchor_nickname", "anchor_user_id", "anchor_display_id",
            "anchor_sec_uid", "room_title_at_start", "room_title_latest",
        )
        values = [
            item for item in values
            if any(needle in str(item.get(field) or "").lower() for field in search_fields)
        ]
    def start_key(session):
        started = _parse_live_start(session["first_ts"])
        return (-started.timestamp() if started else float("inf"), session["monitor_id"])

    return sorted(values, key=start_key)


def _history_record_predicate(kind: str, query: str = ""):
    """kind: all|chat(弹幕)|transcript(语音)|product(商品);query: 内容子串过滤。"""
    kind = kind if kind in _HISTORY_KINDS else "all"
    needle = (query or "")[:100].lower()

    def _predicate(record: dict) -> bool:
        action = str(record.get("message_action") or "")
        if kind == "chat" and action != "消息":
            return False
        if kind == "transcript" and (action != "语音" or "start_offset" not in record):
            return False
        if kind == "product" and action != "商品":
            return False
        if needle:
            searchable = (
                "message_content", "line", "viewer_nickname", "viewer_user_id",
                "viewer_display_id", "viewer_sec_uid",
                "product_title", "product_price_string", "product_shop_name",
            )
            if not any(needle in str(record.get(field) or "").lower() for field in searchable):
                return False
        return True

    return _predicate


def iter_history_records(monitor_id: str, kind: str = "all", query: str = ""):
    """按时间顺序产出任一场次的全部匹配记录(导出用,流式);未知场次产空。"""
    import json

    base_paths = _resolve_history_paths(monitor_id)
    if not base_paths:
        return
    predicate = _history_record_predicate(kind, query)
    _flush_log_handle()
    seen: set[str] = set()
    for log_path in base_paths:
        for segment in _log_segments(log_path):
            if not segment.is_file():
                continue
            try:
                with segment.open("r", encoding="utf-8") as handle:
                    for raw_line in handle:
                        try:
                            record = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(record, dict) or not predicate(record):
                            continue
                        record = ensure_record_identity(record)
                        # 主文件与归档段不重叠;entry_id 去重兜底
                        key = str(record.get("entry_id") or "")
                        if key:
                            if key in seen:
                                continue
                            seen.add(key)
                        record.update(normalize_log_record(record))
                        yield record
            except OSError:
                continue


def get_history_records(
    monitor_id: str,
    kind: str = "all",
    limit: int = 300,
    before: str | None = None,
    query: str = "",
) -> tuple[list[dict], str | None, bool]:
    """读取任一场次(进行中或已停止)的历史记录,按时间游标分页。

    kind: all|chat(弹幕消息)|transcript(语音转写)|product(商品事件);
    query: message_content/line 的大小写不敏感子串过滤。
    未知 monitor_id 返回 ([], None, False)。
    """
    limit = max(1, min(int(limit), 500))
    base_paths = _resolve_history_paths(monitor_id)
    if not base_paths:
        return [], None, False

    records, has_more = _read_historical_logs(
        base_paths, limit, before, predicate=_history_record_predicate(kind, query)
    )
    next_before = _log_cursor(records[0]) if records and records[0].get("timestamp") else None
    return records, next_before, has_more



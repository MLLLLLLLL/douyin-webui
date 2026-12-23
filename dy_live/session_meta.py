# coding=utf-8
"""直播场次的元数据。

记录主播快照（昵称、ID、房间标题）与场次说明文件，供历史回放与导出使用。
状态读取统一经 ``monitor_registry``；隐私脱敏复用 ``utils.live_compliance``。
"""

from __future__ import annotations

import datetime
import json
import secrets
import threading
from pathlib import Path

from loguru import logger

from dy_live import monitor_registry as registry
from utils.live_compliance import mask_identifier_optional, mask_nickname_optional

_identity_salt_lock = threading.Lock()


def session_meta_path(log_path: Path) -> Path:
    """由日志路径推出同名 meta 文件路径。"""
    name = log_path.name
    if name.endswith(".jsonl"):
        name = name[:-len(".jsonl")] + ".meta.json"
    return log_path.with_name(name)


def write_session_manifest(info: dict, live_obj, final_state: dict, export_path) -> None:
    """Write a small session.json next to recordings/transcripts for browsing."""
    session_dir = str(info.get("session_dir") or "")
    if not session_dir:
        try:
            session_dir = live_obj._session_dir()
        except Exception:
            return
    try:
        directory = Path(session_dir)
        directory.mkdir(parents=True, exist_ok=True)
        meta = dict(info.get("session_meta") or {})
        started = info.get("started_at")
        stopped = final_state.get("stopped_at")
        manifest = {
            "schema_version": 1,
            "monitor_id": str(info.get("id") or ""),
            "watch_id": str(info.get("watch_id") or ""),
            "live_id": str(info.get("live_id") or ""),
            "started_at": (datetime.datetime.fromtimestamp(float(started)).astimezone().isoformat(timespec="seconds")
                           if started else ""),
            "stopped_at": (datetime.datetime.fromtimestamp(float(stopped)).astimezone().isoformat(timespec="seconds")
                           if stopped else ""),
            "stop_reason": str(final_state.get("stop_reason") or ""),
            "anchor_nickname": str(meta.get("anchor_nickname") or ""),
            "room_title_at_start": str(meta.get("room_title_at_start") or ""),
            "record_file": "recording.flv" if (directory / "recording.flv").is_file() else "",
            "audio_dir": "audio" if (directory / "audio").is_dir() else "",
            "transcript_files": [
                Path(str(path)).name for path in (final_state.get("transcript_files") or [])
                if Path(str(path)).is_file()
            ],
            "log_file": Path(str(info.get("log_path") or "")).name if info.get("log_path") else "",
            "export_file": Path(str(export_path)).name if export_path else "",
        }
        tmp = directory / ".session.json.tmp"
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(directory / "session.json")
    except (OSError, ValueError, TypeError) as exc:
        logger.warning(f"[monitor] 写入场次说明失败: {exc}")


def identity_mask_salt() -> str:
    """Return a local secret used for irreversible privacy-mode identifiers."""
    salt_path = registry.logs_dir / ".privacy_salt"
    # 首次并发创建会各自生成不同盐并把同一个 .tmp 互相覆盖，导致同一
    # 观众出现两种摘要；创建过程串行化后可保证全进程只认一个盐。
    with _identity_salt_lock:
        try:
            if salt_path.is_file():
                value = salt_path.read_text(encoding="utf-8").strip()
                if value:
                    return value
            salt_path.parent.mkdir(parents=True, exist_ok=True)
            value = secrets.token_hex(32)
            temporary = salt_path.with_suffix(".tmp")
            temporary.write_text(value, encoding="utf-8")
            temporary.replace(salt_path)
            return value
        except OSError:
            # Privacy remains protected even when the local state directory is unavailable.
            return "douyin-live-privacy-fallback"


def read_session_meta(monitor_id: str, room_name: str = "") -> dict:
    """读取场次元数据：优先内存缓存，其次同名 meta 文件。"""
    with registry.lock:
        active = registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id) or {}
        cached = active.get("session_meta")
        log_path = active.get("log_path")
    if isinstance(cached, dict):
        return dict(cached)
    path = session_meta_path(Path(log_path)) if log_path else registry.logs_dir / f"live_{room_name}_{monitor_id}.meta.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def update_session_meta(monitor_id: str, room_info: dict) -> None:
    """Persist a session-level presenter/title snapshot without blocking monitoring."""
    with registry.lock:
        info = registry.monitors.get(monitor_id)
        if info is None:
            return
        log_path = Path(info["log_path"])
        existing = dict(info.get("session_meta") or {})
        privacy_mask = bool(info.get("privacy_mask", False))
        room_url = str(info.get("room_url") or "")
        room_web_id = str(info.get("live_id") or "")
        watch_id = str(info.get("watch_id") or "")
        previous_monitor_id = str(info.get("previous_monitor_id") or "")
        restart_interrupted = bool(info.get("restart_interrupted", False))
    if not existing:
        existing = read_session_meta(monitor_id, room_web_id)

    salt = identity_mask_salt() if privacy_mask else ""

    def _protected(key: str) -> str:
        value = str(room_info.get(key) or "")
        if key == "anchor_nickname":
            return mask_nickname_optional(value, privacy_mask)
        return mask_identifier_optional(value, privacy_mask, salt)

    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    title = str(room_info.get("room_title") or "")
    meta = {
        "schema_version": 1,
        "monitor_id": monitor_id,
        "watch_id": watch_id,
        "previous_monitor_id": previous_monitor_id,
        "restart_interrupted": restart_interrupted,
        "room_web_id": room_web_id,
        "room_id": str(room_info.get("room_id") or existing.get("room_id") or ""),
        "room_url": room_url,
        "captured_at": existing.get("captured_at") or now,
        "last_seen_at": now,
        "anchor_nickname": existing.get("anchor_nickname") or _protected("anchor_nickname"),
        "anchor_user_id": existing.get("anchor_user_id") or _protected("anchor_user_id") or _protected("anchor_id"),
        "anchor_display_id": existing.get("anchor_display_id") or _protected("anchor_display_id"),
        "anchor_sec_uid": existing.get("anchor_sec_uid") or _protected("anchor_sec_uid") or _protected("sec_uid"),
        "room_title_at_start": existing.get("room_title_at_start") or title,
        "room_title_latest": title or existing.get("room_title_latest") or "",
    }
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        destination = session_meta_path(log_path)
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(destination)
        with registry.lock:
            current = registry.monitors.get(monitor_id)
            if current is not None:
                current["session_meta"] = meta
                current["anchor_id"] = str(room_info.get("anchor_id") or current.get("anchor_id") or room_web_id)
    except OSError as exc:
        logger.warning(f"[monitor] session metadata write failed: {exc}")

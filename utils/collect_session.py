
from __future__ import annotations

import hashlib

import json

import os

import shutil

from dataclasses import dataclass

from datetime import datetime, timezone

from pathlib import Path

from typing import Any, Callable, Iterable

from urllib.parse import unquote

import re

SESSION_VERSION = 1

SESSION_DIR_NAME = "collect_sessions"

def utc_now() -> str:

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def normalize_target(value: str) -> str:

    target = unquote((value or "").strip())

    if not target:

        return ""

    parts = target.split()

    for part in parts:

        lowered = part.lower()

        if lowered.startswith("http://") or lowered.startswith("https://"):

            return part.rstrip("，。；;）)]>")

    return " ".join(parts)

def normalize_output_dir(value: str) -> str:

    if not value:

        return ""

    return os.path.abspath(os.path.expanduser(value))

@dataclass(frozen=True)

class CollectSessionConfig:

    mode: str

    target: str

    output_dir: str = ""

    save_media: bool = False

    save_excel: bool = False

    save_unified: bool = True

    video_quality: str = "auto"

    def normalized(self) -> dict[str, Any]:

        return {

            "mode": self.mode,

            "target": normalize_target(self.target),

            "output_dir": normalize_output_dir(self.output_dir),

            "save_media": bool(self.save_media),

            "save_excel": bool(self.save_excel),

            "save_unified": bool(self.save_unified),

            "video_quality": self.video_quality or "auto",

        }

def build_session_id(config: CollectSessionConfig) -> str:

    payload = json.dumps(config.normalized(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def session_dir(runtime_root: str | Path) -> Path:

    return Path(runtime_root) / "datas" / SESSION_DIR_NAME

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _validate_session_id(session_id: str) -> str:
    """校验采集会话 ID：仅允许 [A-Za-z0-9_-]，防止路径穿越。

    session_id 会被直接拼接到文件路径中，必须白名单校验，
    非法输入（含 / \\ .. 等）抛 ValueError。
    """
    value = str(session_id or "")
    if not _SESSION_ID_RE.match(value):
        raise ValueError(
            f"非法的会话 ID: {session_id!r}（仅允许字母、数字、-、_，长度 1-128）"
        )
    return value


def session_path(runtime_root: str | Path, session_id: str) -> Path:

    return session_dir(runtime_root) / f"{_validate_session_id(session_id)}.json"

def results_path(runtime_root: str | Path, session_id: str) -> Path:

    return session_dir(runtime_root) / f"{_validate_session_id(session_id)}_results.jsonl"

def events_path(runtime_root: str | Path, session_id: str) -> Path:

    return session_dir(runtime_root) / f"{_validate_session_id(session_id)}_events.jsonl"


def _read_events(path: Path) -> list[tuple[str, str]]:
    """读取完成/失败事件日志；坏行与未知 kind 一律跳过。"""
    events: list[tuple[str, str]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                value = line.strip()
                if not value:
                    continue
                try:
                    event = json.loads(value)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("kind") or "")
                item_id = str(event.get("id") or "")
                if kind in {"completed", "failed"} and item_id:
                    events.append((kind, item_id))
    except OSError:
        pass
    return events


def _merge_events(data: dict[str, Any], events: list[tuple[str, str]]) -> None:
    """把事件日志合并回会话数据；保持已有顺序并去重。"""
    completed = [str(item) for item in data.get("completed_ids", [])]
    failed = [str(item) for item in data.get("failed_ids", [])]
    completed_seen = set(completed)
    failed_seen = set(failed)
    for kind, item_id in events:
        if kind == "completed" and item_id not in completed_seen:
            completed.append(item_id)
            completed_seen.add(item_id)
        elif kind == "failed" and item_id not in failed_seen:
            failed.append(item_id)
            failed_seen.add(item_id)
    data["completed_ids"] = completed
    data["failed_ids"] = failed

def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:

    path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")

    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    os.replace(tmp_path, path)

def _read_json(path: Path) -> dict[str, Any]:

    return json.loads(path.read_text(encoding="utf-8"))

def _backup_corrupt_file(path: Path) -> Path:

    backup = path.with_suffix(f"{path.suffix}.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}")

    shutil.move(str(path), str(backup))

    return backup

def new_session_data(session_id: str, config: CollectSessionConfig) -> dict[str, Any]:

    now = utc_now()

    normalized = config.normalized()

    return {

        "version": SESSION_VERSION,

        "session_id": session_id,

        "mode": normalized["mode"],

        "target": normalized["target"],

        "target_display": normalized["target"],

        "output": {

            "output_dir": normalized["output_dir"],

            "save_media": normalized["save_media"],

            "save_excel": normalized["save_excel"],

            "save_unified": normalized["save_unified"],

            "video_quality": normalized["video_quality"],

        },

        "status": "running",

        "total": 0,

        "completed_ids": [],

        "failed_ids": [],

        "current_id": "",

        "created_at": now,

        "updated_at": now,

        "pause_requested": False,

    }

class CollectSession:

    def __init__(self, runtime_root: str | Path, data: dict[str, Any]) -> None:

        self.runtime_root = Path(runtime_root)

        self.data = data

        self._completed = {str(item) for item in self.data.get("completed_ids", [])}

        self._failed = {str(item) for item in self.data.get("failed_ids", [])}

        self._completed_frozen = frozenset(self._completed)

        self._failed_frozen = frozenset(self._failed)

        self._file_signature = self._stat_signature()

    def _stat_signature(self) -> tuple[int, int] | None:

        try:

            stat = self.path.stat()

            return stat.st_mtime_ns, stat.st_size

        except OSError:

            return None

    @property

    def session_id(self) -> str:

        return str(self.data["session_id"])

    @property

    def path(self) -> Path:

        return session_path(self.runtime_root, self.session_id)

    @property

    def results_path(self) -> Path:

        return results_path(self.runtime_root, self.session_id)

    @property

    def completed_ids(self) -> frozenset[str]:

        return self._completed_frozen

    @property

    def failed_ids(self) -> frozenset[str]:

        return self._failed_frozen

    @property

    def completed_count(self) -> int:

        return len(self._completed)

    @property

    def total(self) -> int:

        return int(self.data.get("total") or 0)

    @property

    def status(self) -> str:

        return str(self.data.get("status") or "")

    def save(self) -> None:

        self.data["updated_at"] = utc_now()

        _atomic_write_json(self.path, self.data)

        self._file_signature = self._stat_signature()

    def reload(self) -> None:

        if self.path.exists():

            self.data = _read_json(self.path)

            _merge_events(self.data, _read_events(events_path(self.runtime_root, self.session_id)))

            self._completed = {str(item) for item in self.data.get("completed_ids", [])}

            self._failed = {str(item) for item in self.data.get("failed_ids", [])}

            self._completed_frozen = frozenset(self._completed)

            self._failed_frozen = frozenset(self._failed)

            self._file_signature = self._stat_signature()

    def set_total(self, total: int) -> None:

        self.data["total"] = max(0, int(total or 0))

        self.save()

    def set_running(self) -> None:

        self.data["status"] = "running"

        self.data["pause_requested"] = False

        self.save()

    def set_current(self, item_id: str) -> None:

        self.data["current_id"] = str(item_id or "")

        self.save()

    def request_pause(self) -> None:

        self.data["pause_requested"] = True

        if self.data.get("status") == "running":

            self.data["status"] = "pause_requested"

        self.save()

    def is_pause_requested(self) -> bool:

        signature = self._stat_signature()

        if signature != self._file_signature:

            self.reload()

        return bool(self.data.get("pause_requested"))

    def mark_paused(self) -> None:

        self.data["status"] = "paused"

        self.data["current_id"] = ""

        self.data["pause_requested"] = False

        self.save()

    def mark_completed(self, item_id: str, work_info: dict[str, Any] | None = None) -> bool:

        normalized_id = str(item_id or "").strip()

        if not normalized_id:

            return False

        if normalized_id in self._completed:

            self.data["current_id"] = ""

            return False

        self._completed.add(normalized_id)

        self._completed_frozen = frozenset(self._completed)

        self.data.setdefault("completed_ids", []).append(normalized_id)

        self.data["current_id"] = ""

        self._append_event("completed", normalized_id)

        if work_info:

            self.append_result(work_info)

        return True

    def mark_failed(self, item_id: str) -> None:

        normalized_id = str(item_id or "").strip()

        if not normalized_id:

            return

        if normalized_id not in self._failed:

            self._failed.add(normalized_id)

            self._failed_frozen = frozenset(self._failed)

            self.data.setdefault("failed_ids", []).append(normalized_id)

            self._append_event("failed", normalized_id)

        self.data["current_id"] = ""

    def _append_event(self, kind: str, item_id: str) -> None:
        """完成/失败逐条追加，避免每处理一项就整份重写会话 JSON。"""
        path = events_path(self.runtime_root, self.session_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    {"kind": kind, "id": item_id}, ensure_ascii=False, separators=(",", ":")
                ) + "\n")
        except OSError:
            # 事件日志不可写时退回整份保存，保证完成状态不丢。
            self.save()

    def mark_finished(self) -> None:

        self.data["status"] = "completed"

        self.data["current_id"] = ""

        self.data["pause_requested"] = False

        self.save()

    def append_result(self, work_info: dict[str, Any]) -> None:

        self.results_path.parent.mkdir(parents=True, exist_ok=True)

        with self.results_path.open("a", encoding="utf-8") as handle:

            handle.write(json.dumps(work_info, ensure_ascii=False, separators=(",", ":")) + "\n")

    def load_results(self) -> list[dict[str, Any]]:

        if not self.results_path.exists():

            return []

        rows: list[dict[str, Any]] = []

        seen: set[str] = set()

        with self.results_path.open("r", encoding="utf-8") as handle:

            for line in handle:

                value = line.strip()

                if not value:

                    continue

                try:

                    item = json.loads(value)

                except json.JSONDecodeError:

                    continue

                work_id = str(item.get("work_id") or item.get("aweme_id") or "")

                if work_id and work_id in seen:

                    continue

                if work_id:

                    seen.add(work_id)

                rows.append(item)

        return rows

    def pending_items(self, items: Iterable[Any], id_getter: Callable[[Any], str]) -> list[Any]:

        completed = self.completed_ids

        return [item for item in items if str(id_getter(item) or "") not in completed]

def load_session(runtime_root: str | Path, session_id: str) -> CollectSession | None:

    path = session_path(runtime_root, session_id)

    if not path.exists():

        return None

    try:

        data = _read_json(path)

    except json.JSONDecodeError:

        _backup_corrupt_file(path)

        return None

    _merge_events(data, _read_events(events_path(runtime_root, session_id)))

    return CollectSession(runtime_root, data)

def create_session(runtime_root: str | Path, config: CollectSessionConfig, session_id: str | None = None) -> CollectSession:

    resolved_id = session_id or build_session_id(config)

    session = CollectSession(runtime_root, new_session_data(resolved_id, config))

    session.save()

    result_file = session.results_path

    if result_file.exists():

        result_file.unlink()

    event_file = events_path(runtime_root, resolved_id)

    if event_file.exists():

        event_file.unlink()

    return session

def open_session(

    runtime_root: str | Path,

    config: CollectSessionConfig,

    collect_session: str = "auto",

    *,

    resume: bool = False,

    resume_if_exists: bool = False,

) -> CollectSession:

    session_id = build_session_id(config) if not collect_session or collect_session == "auto" else collect_session

    existing = load_session(runtime_root, session_id)

    if resume:

        if existing is None:

            raise FileNotFoundError(f"未找到采集会话: {session_id}")

        existing.set_running()

        return existing

    if resume_if_exists and existing is not None:

        existing.set_running()

        return existing

    return create_session(runtime_root, config, session_id)

def request_pause(runtime_root: str | Path, session_id: str) -> bool:

    session = load_session(runtime_root, session_id)

    if session is None:

        return False

    session.request_pause()

    return True

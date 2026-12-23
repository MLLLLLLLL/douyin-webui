"""Small append-only completion ledger shared by media producers.

Only producers register files after closing their final output. One append write
keeps independent CLI/server producers from overwriting each other's records.
No network requests, media reads, or web-framework imports belong here.
"""
from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path

from utils.app_paths import get_runtime_root

INDEX_DIRECTORY = ".device-downloads"
INDEX_FILENAME = "media-index.jsonl"
_lock = threading.Lock()
_generation = 0
_SUFFIXES = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".flv", ".ts", ".mpeg", ".mpg",
                       ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".aiff"})


def _local_regular_path(raw: str | Path, *, directory=False) -> Path | None:
    value = str(raw)
    normalized = value.replace("\\", "/")
    if not value or "\x00" in value or normalized.startswith("//") or "://" in value or ".." in normalized.split("/"):
        return None
    path = Path(os.path.abspath(value))
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            return None
    current = Path(path.anchor)
    try:
        for part in path.parts[1:]:
            current /= part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                return None
        info = path.lstat()
        return path if (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)) else None
    except (OSError, ValueError):
        return None


def catalog_generation() -> int:
    """进程内完成记录版本号；设备目录缓存据此失效。"""
    return _generation


def register_media_file(path: str | Path, *, source: str = "collection") -> bool:
    """Record a completed local media file, best-effort without failing capture."""
    global _generation
    try:
        path = _local_regular_path(path)
        if path is None or path.suffix.lower() not in _SUFFIXES or source not in {"collection", "live"}:
            return False
        info = path.lstat()
        if info.st_size <= 0:
            return False
        raw = os.environ.get("DOUYIN_GET_RUNTIME_ROOT", "").strip()
        runtime = _local_regular_path(raw or get_runtime_root(), directory=True)
        if runtime is None:
            return False
        # Keep trusted completion records outside the browser-writable datas
        # sandbox. Never import the legacy export-writable datas ledger.
        data = runtime / INDEX_DIRECTORY
        try:
            data.lstat()
        except FileNotFoundError:
            try:
                data.mkdir(mode=0o700)
            except FileExistsError:
                pass
            except OSError:
                return False
        except OSError:
            return False
        if _local_regular_path(data, directory=True) is None:
            return False
        destination = data / INDEX_FILENAME
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            if _local_regular_path(destination) is None:
                return False
        record = json.dumps({"version": 1, "path": str(path), "size": info.st_size, "mtime_ns": info.st_mtime_ns,
                             "source": source}, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with _lock:
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
            try:
                ok = os.write(fd, record) == len(record)
                if ok:
                    _generation += 1
                return ok
            finally:
                os.close(fd)
    except (OSError, ValueError):
        return False


def completed_media_records(runtime: Path) -> list[dict]:
    """Read only the dedicated ledger; a damaged trailing append is ignored."""
    path = _local_regular_path(runtime / INDEX_DIRECTORY / INDEX_FILENAME)
    if path is None:
        return []
    records = {}
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                    if (isinstance(value, dict) and value.get("version") == 1
                            and isinstance(value.get("path"), str) and value.get("source") in {"collection", "live"}
                            and type(value.get("size")) is int and value["size"] > 0
                            and type(value.get("mtime_ns")) is int and value["mtime_ns"] > 0):
                        records[value["path"]] = value
                except (ValueError, TypeError):
                    continue
    except (OSError, UnicodeError):
        pass
    return list(records.values())

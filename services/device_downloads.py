"""Authenticated, bounded device downloads from the application's media catalog.

Client requests contain opaque IDs, never filesystem paths. Unindexed collection
files need a quiet period; workflow and task records provide stronger completion
evidence. Live chunks are never catalogued. ZIPs stay on disk for mobile retries.
"""
from __future__ import annotations

import errno
import hashlib
import mimetypes
import os
import re
import shutil
import stat
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Annotated, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from utils.app_paths import get_runtime_root
from utils.auth import require_auth
from utils.filename_safety import safe_filename
from utils.media_catalog import INDEX_DIRECTORY, INDEX_FILENAME, catalog_generation, completed_media_records

MAX_ARCHIVE_FILES = 100
MAX_ARCHIVE_BYTES = 2 * 1024 ** 3
ARCHIVE_TTL_SECONDS = 30 * 60
_MAX_RETAINED_BYTES = 4 * 1024 ** 3
_MAX_RETAINED_ARCHIVES = 16
_QUIET_SECONDS = 5
_CATALOG_TTL_SEC = 2.0
_VIDEO_SUFFIXES = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".flv", ".ts", ".mpeg", ".mpg"})
_AUDIO_SUFFIXES = frozenset({".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".aiff"})
_MEDIA_SUFFIXES = _VIDEO_SUFFIXES | _AUDIO_SUFFIXES
_CLOUD_ADMISSION_ERRORS = frozenset({"cloud_input_too_large", "cloud_batch_limit_reached", "cloud_budget_exceeded"})
_PRIVATE_DIRS = frozenset({"secrets", "config", "sqlite", "model", "models", "transcribe", "workflows", "downloads", "device_downloads", ".git"})
_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")
_ARCHIVE_PATTERN = re.compile(r"^[a-f0-9]{32}$")
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message}, headers=_HEADERS)


def _lexical_local(raw: str | Path) -> Path | None:
    """Reject UNC, URI, parent traversal and Windows devices before any I/O."""
    value = str(raw)
    normalized = value.replace("\\", "/")
    if not value or "\x00" in value or normalized.startswith("//") or "://" in value:
        return None
    if ".." in normalized.split("/"):
        return None
    path = Path(os.path.abspath(os.path.expanduser(value)))
    if os.name == "nt":
        # A mapped SMB drive is a network path too. GetDriveType does not resolve
        # a remote pathname or open the share.
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            return None
        if any(part.rstrip(". ").split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
               or ":" in part for part in path.parts[1:]):
            return None
    return path


def _safe_local(raw: str | Path, *, directory: bool = False) -> Path | None:
    """Walk with lstat, rejecting links/reparse points before following parents."""
    path = _lexical_local(raw)
    if path is None:
        return None
    try:
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current /= part
            result = current.lstat()
            if stat.S_ISLNK(result.st_mode) or getattr(result, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024):
                return None
        if directory and not stat.S_ISDIR(path.lstat().st_mode):
            return None
        return path
    except (OSError, ValueError):
        return None


def _relative(root: Path, value: str) -> Path | None:
    normalized = str(value).replace("\\", "/")
    if not normalized or normalized.startswith("/") or PureWindowsPath(normalized).drive:
        return None
    if any(part in {"", ".", ".."} for part in normalized.split("/")):
        return None
    candidate = _lexical_local(root / Path(normalized))
    return candidate if candidate is not None and candidate.is_relative_to(root) else None


def _safe_name(value: str) -> str:
    # Every archive member is a basename, safe on Windows and Unix extractors.
    return safe_filename(value, fallback="媒体文件", max_length=180)


@dataclass(frozen=True)
class _Media:
    path: Path
    name: str
    source: str
    size: int
    mtime_ns: int
    device: int
    inode: int

    @property
    def id(self) -> str:
        return hashlib.sha256(os.path.normcase(str(self.path)).encode("utf-8")).hexdigest()

    def public(self) -> dict:
        return {"id": self.id, "name": self.name,
                "kind": "video" if self.path.suffix.lower() in _VIDEO_SUFFIXES else "audio",
                "size_bytes": self.size,
                "modified_at": datetime.fromtimestamp(self.mtime_ns / 1e9, timezone.utc).isoformat(),
                "source": self.source, "download_url": f"/api/downloads/files/{self.id}/download"}


class DeviceDownloads:
    def __init__(self, get_workflow_store: Callable, get_transcribe_store: Callable):
        self.get_workflow_store = get_workflow_store
        self.get_transcribe_store = get_transcribe_store
        self._archive_lock = threading.RLock()
        self._archive_jobs = threading.BoundedSemaphore(2)
        self._archives: dict[str, tuple[Path, str, float, int]] = {}
        self._reserved_bytes = 0
        self._catalog_lock = threading.Lock()
        self._catalog_cache: tuple[float, int, tuple[int, int] | None, dict[str, _Media]] | None = None

    def _runtime(self) -> Path:
        # Check an environment override *before* get_runtime_root resolves it.
        raw = os.environ.get("DOUYIN_GET_RUNTIME_ROOT", "").strip()
        root = _safe_local(raw or get_runtime_root(), directory=True)
        if root is None:
            raise _error(503, "media_storage_unavailable", "媒体存储目录不可用")
        return root

    def _media_roots(self, runtime: Path) -> list[Path]:
        data = _safe_local(runtime / "datas", directory=True)
        if data is None:
            return []
        roots = [data / "media_datas"]
        roots.extend(data / "Downloads" / kind / "media_datas" for kind in ("single", "user", "search", "deep"))
        # Custom collection output often uses datas/<collection>/media_datas.
        # Inspect directory names at this single level, never recurse over datas.
        try:
            with os.scandir(data) as entries:
                roots.extend(Path(entry.path) / "media_datas" for entry in entries
                             if not entry.name.startswith(".") and entry.name.lower() not in _PRIVATE_DIRS
                             and entry.name != "media_datas" and entry.is_dir(follow_symlinks=False))
        except OSError:
            pass
        return [root for root in roots if _safe_local(root, directory=True) is not None]

    @staticmethod
    def _walk(root: Path):
        pending = [root]
        while pending:
            directory = pending.pop()
            if _safe_local(directory, directory=True) is None:
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.name.startswith(".") or entry.name.lower() in _PRIVATE_DIRS:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            yield Path(entry.path)
            except OSError:
                continue

    @staticmethod
    def _pages(store, method: str):
        offset = 0
        while True:
            page = getattr(store, method)(limit=200, offset=offset)
            items = page.get("items", [])
            yield from items
            offset += len(items)
            if not items or offset >= page.get("total", offset):
                return

    def _ledger_signature(self, runtime: Path) -> tuple[int, int] | None:
        try:
            info = (runtime / INDEX_DIRECTORY / INDEX_FILENAME).stat()
            return info.st_mtime_ns, info.st_size
        except OSError:
            return None

    def _invalidate_catalog(self) -> None:
        with self._catalog_lock:
            self._catalog_cache = None

    @staticmethod
    def _catalog_unchanged(items: dict[str, _Media]) -> bool:
        """缓存项的文件 stat 必须与扫描时一致；删除/改写/替换会触发重建。"""
        for item in items.values():
            try:
                info = os.lstat(item.path)
            except OSError:
                return False
            if (info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino) != (
                item.size, item.mtime_ns, item.device, item.inode
            ):
                return False
        return True

    def catalog(self, *, force: bool = False) -> dict[str, _Media]:
        """返回媒体目录；短时间内复用上次扫描，完成记录或文件变化时立即失效。"""
        runtime = self._runtime()
        now = time.monotonic()
        generation = catalog_generation()
        ledger_signature = self._ledger_signature(runtime)
        if not force:
            with self._catalog_lock:
                cached = self._catalog_cache
                if (
                    cached is not None
                    and cached[0] > now - _CATALOG_TTL_SEC
                    and cached[1] == generation
                    and cached[2] == ledger_signature
                    and self._catalog_unchanged(cached[3])
                ):
                    return cached[3]
        items = self._build_catalog()
        with self._catalog_lock:
            self._catalog_cache = (time.monotonic(), catalog_generation(), self._ledger_signature(runtime), items)
        return items

    def _build_catalog(self) -> dict[str, _Media]:
        runtime = self._runtime()
        roots = self._media_roots(runtime)
        items: dict[str, _Media] = {}
        blocked: set[Path] = set()
        completion_records = {}
        for record in completed_media_records(runtime):
            path = _lexical_local(record["path"])
            if path is not None:
                completion_records[path] = record

        def add(path, source, *, quiet=False, name=None, expected_size=None, expected_mtime=None, relative_root=None, completed=False):
            if path is None or (path in blocked and not completed) or path.suffix.lower() not in _MEDIA_SUFFIXES:
                return
            # Only historical files without completion evidence need temporary
            # name heuristics. Completed work titles and nicknames are user data.
            parts = path.relative_to(relative_root).parts if relative_root is not None else (path.name,)
            if not completed and any(part.lower().startswith(("temp_", "chunk_", ".")) or part.lower().endswith((".part", ".tmp", ".download"))
                                     for part in parts):
                return
            checked = _safe_local(path)
            if checked is None:
                return
            try:
                info = checked.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                    return
                record = completion_records.get(path)
                if record is not None and (info.st_size != record["size"] or info.st_mtime_ns != record["mtime_ns"]):
                    # A known completion that no longer matches cannot be
                    # revived by a manifest or the historical quiet-file scan.
                    return
                if expected_size is not None and info.st_size != expected_size:
                    return
                if expected_mtime is not None and info.st_mtime_ns != expected_mtime:
                    return
                if quiet and time.time() - info.st_mtime < _QUIET_SECONDS:
                    return
                display = name or checked.name
                if name is None and checked.stem.lower() in {"video", "audio", "full_audio", "download", "media", "recording"}:
                    parent = checked.parent
                    if checked.stem.lower() in {"audio", "full_audio"} and parent.name.lower() == "audio":
                        display = f"{parent.parent.name}{checked.suffix}"
                    else:
                        display = f"{parent.name}{checked.suffix}"
                item = _Media(checked, _safe_name(display), source, info.st_size,
                              info.st_mtime_ns, info.st_dev, info.st_ino)
                items.setdefault(item.id, item)
            except OSError:
                return

        workflow_store = self.get_workflow_store()
        workflow_roots = []
        downloaded = []
        for public in self._pages(workflow_store, "list_workflows"):
            workflow = workflow_store.get_workflow(public["workflow_id"])
            if workflow is None:
                continue
            root = _safe_local(workflow.download_dir, directory=True)
            if root is None:
                continue
            workflow_roots.append(root)
            try:
                manifest = workflow_store.get_manifest_items(workflow.workflow_id)
            except (KeyError, OSError, ValueError):
                continue
            for entry in manifest:
                path = _relative(root, entry.relative_path)
                if path is None:
                    continue
                # Manifest evidence must validate on its own; a failed size
                # check must never fall through to the weaker directory scan.
                blocked.add(path)
                cloud_rejected = (entry.status == "failed" and entry.error_code in _CLOUD_ADMISSION_ERRORS
                                  and type(entry.size_bytes) is int and entry.size_bytes > 0)
                if entry.status == "downloaded" or cloud_rejected:
                    downloaded.append((path, f"{entry.title}{path.suffix}" if entry.title else None, root, entry.size_bytes))
        for path, name, root, size_bytes in downloaded:
            add(path, "workflow", name=name, expected_size=size_bytes, relative_root=root, completed=True)
        for path, record in completion_records.items():
            root = next((root for root in roots if path.is_relative_to(root)), None) if path is not None else None
            add(path, record["source"], expected_size=record["size"], expected_mtime=record["mtime_ns"], relative_root=root, completed=True)
        for root in roots:
            for path in self._walk(root):
                # The recorder writes its final FLV name throughout capture.
                # Only its closed-file completion record can publish a FLV,
                # even when a user chose a collection directory for recording.
                if path.suffix.lower() == ".flv":
                    continue
                add(path, "collection", quiet=True, relative_root=root)

        # Monitor termination can precede recorder exit. Never infer completion
        # from stopped/error states here; startup migrates legacy closed files.

        task_store = self.get_transcribe_store()
        task_root = _safe_local(task_store.root, directory=True)
        source_roots = roots + workflow_roots + [runtime / "datas" / "transcribe" / "drafts"]
        for raw in os.environ.get("TRANSCRIBE_ALLOWED_ROOTS", "").split(os.pathsep):
            if raw.strip():
                allowed = _safe_local(raw.strip(), directory=True)
                if allowed is not None:
                    source_roots.append(allowed)
        for public in self._pages(task_store, "list_tasks"):
            task = task_store.get_task(public["task_id"])
            if task is None or task.status not in {"done", "failed", "cancelled", "interrupted"}:
                continue
            if task_root is not None and re.fullmatch(r"[\w-]+", task.task_id):
                source_name = str((task.source or {}).get("display_name") or task.task_id)
                # The runner writes audio_size_bytes only after ffmpeg has
                # completed. Interrupted extraction can leave a nonempty WAV
                # behind when retain_audio is set; it is not a finished file.
                if task.status == "done" or task.audio_size_bytes:
                    base = Path(source_name).stem
                    if base.lower() in {"video", "audio", "media", "download", "full_audio"}:
                        short_id = re.sub(r"[^A-Za-z0-9]", "", str(task.task_id))[-6:]
                        if short_id:
                            base = f"{base}_{short_id}"
                    add(task_root / task.task_id / "audio.wav", "transcribe",
                        name=f"{base}_音频.wav", expected_size=task.audio_size_bytes, relative_root=task_root, completed=True)
            source = _lexical_local(task.resolved_path) if task.resolved_path else None
            source_root = next((root for root in source_roots if source.is_relative_to(root)), None) if source is not None else None
            if source_root is not None and task.media_size_bytes:
                add(source, "transcribe", quiet=True, expected_size=task.media_size_bytes, relative_root=source_root, completed=True)
        self.cleanup()
        return items

    @staticmethod
    def _recheck(item: _Media) -> None:
        checked = _safe_local(item.path)
        try:
            info = checked.lstat() if checked is not None else None
            if info is not None and stat.S_ISREG(info.st_mode) and (info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino) == (item.size, item.mtime_ns, item.device, item.inode):
                return
        except OSError:
            pass
        raise _error(409, "media_changed", "媒体文件已变化或被删除，请刷新后重试")

    def media_response(self, item_id: str) -> FileResponse:
        if not _ID_PATTERN.fullmatch(item_id):
            raise _error(404, "media_not_found", "媒体文件不存在或已失效")
        item = self.catalog().get(item_id)
        if item is None:
            item = self.catalog(force=True).get(item_id)
            if item is None:
                raise _error(404, "media_not_found", "媒体文件不存在或已失效")
        try:
            self._recheck(item)
        except Exception:
            # 缓存可能落后于外部删除/替换：重建后区分 404 与 409。
            self._invalidate_catalog()
            fresh = self.catalog(force=True).get(item_id)
            if fresh is None:
                raise _error(404, "media_not_found", "媒体文件不存在或已失效")
            self._recheck(fresh)
            item = fresh
        return FileResponse(item.path, filename=item.name, media_type=mimetypes.guess_type(item.name)[0] or "application/octet-stream", headers=_HEADERS)

    def _archive_root(self) -> Path:
        root = self._runtime() / "datas" / "device_downloads"
        # Refuse a replaced parent or archive directory before mkdir/unlink.
        if _safe_local(root.parent, directory=True) is None:
            raise _error(503, "archive_storage_unavailable", "打包存储目录不可用")
        try:
            root.lstat()
        except FileNotFoundError:
            try:
                root.mkdir(mode=0o700)
            except FileExistsError:
                pass
            except OSError:
                raise _error(503, "archive_storage_unavailable", "打包存储目录不可用") from None
        except OSError:
            raise _error(503, "archive_storage_unavailable", "打包存储目录不可用") from None
        if _safe_local(root, directory=True) is None:
            raise _error(503, "archive_storage_unavailable", "打包存储目录不可用")
        return root

    def cleanup(self) -> None:
        root = self._runtime() / "datas" / "device_downloads"
        if _safe_local(root, directory=True) is None:
            return
        now = time.time()
        with self._archive_lock:
            for key, (path, _, expires, _) in list(self._archives.items()):
                if expires <= now:
                    self._archives.pop(key, None)
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
            # Also clean expired packs left by a previous process, without
            # descending into directories or following symlinks.
            try:
                for path in root.iterdir():
                    if not re.fullmatch(r"[a-f0-9]{32}\.(zip|part)", path.name):
                        continue
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and now - info.st_mtime > ARCHIVE_TTL_SECONDS:
                        path.unlink(missing_ok=True)
            except OSError:
                pass

    def create_archive(self, ids: list[str]) -> dict:
        if not self._archive_jobs.acquire(blocking=False):
            raise _error(429, "archive_busy", "已有两个打包任务进行中，请稍后重试")
        reserved = 0
        partial = final = None
        try:
            catalog = self.catalog(force=True)
            unique = list(dict.fromkeys(ids))
            if any(item_id not in catalog for item_id in unique):
                raise _error(404, "media_not_found", "选中的媒体文件已失效，请刷新后重试")
            items = [catalog[item_id] for item_id in unique]
            total = sum(item.size for item in items)
            if total > MAX_ARCHIVE_BYTES:
                raise _error(413, "archive_too_large", "单次打包总大小不能超过 2 GiB，请减少选择")
            root = self._archive_root()
            with self._archive_lock:
                if len(self._archives) >= _MAX_RETAINED_ARCHIVES or sum(entry[3] for entry in self._archives.values()) + self._reserved_bytes + total > _MAX_RETAINED_BYTES:
                    raise _error(429, "archive_storage_busy", "临时下载包较多，请在旧包过期后重试")
                if shutil.disk_usage(root).free < total + self._reserved_bytes + 16 * 1024 ** 2:
                    raise _error(507, "insufficient_storage", "服务器磁盘空间不足，无法打包")
                self._reserved_bytes += total
                reserved = total
            archive_id = uuid.uuid4().hex
            partial, final = root / f"{archive_id}.part", root / f"{archive_id}.zip"
            used: set[str] = set()
            with zipfile.ZipFile(partial, "x", compression=zipfile.ZIP_STORED, allowZip64=True, strict_timestamps=False) as pack:
                for item in items:
                    self._recheck(item)
                    name = item.name
                    counter = 2
                    while name.casefold() in used:
                        name = f"{Path(item.name).stem} ({counter}){Path(item.name).suffix}"
                        counter += 1
                    used.add(name.casefold())
                    pack.write(item.path, arcname=name)
                    self._recheck(item)
            partial.replace(final)
            filename = f"媒体下载_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
            with self._archive_lock:
                self._archives[archive_id] = (final, filename, time.time() + ARCHIVE_TTL_SECONDS, final.stat().st_size)
            return {"download_url": f"/api/downloads/archives/{archive_id}", "filename": filename, "expires_in": ARCHIVE_TTL_SECONDS}
        except OSError as exc:
            code = 507 if exc.errno in {errno.ENOSPC, errno.EDQUOT} else 503
            raise _error(code, "archive_failed", "服务器空间不足或媒体文件无法读取，请稍后重试") from None
        finally:
            # Cleanup must never skip the quota release: a lock-free iteration
            # here could raise RuntimeError while another request mutates
            # _archives, permanently leaking a BoundedSemaphore slot.
            try:
                if partial is not None:
                    try:
                        partial.unlink(missing_ok=True)
                    except OSError:
                        pass
                if final is not None:
                    with self._archive_lock:
                        retained = any(entry[0] == final for entry in self._archives.values())
                    if not retained:
                        try:
                            final.unlink(missing_ok=True)
                        except OSError:
                            pass
            finally:
                with self._archive_lock:
                    self._reserved_bytes -= reserved
                self._archive_jobs.release()

    def archive_response(self, archive_id: str) -> FileResponse:
        self.cleanup()
        with self._archive_lock:
            entry = self._archives.get(archive_id) if _ARCHIVE_PATTERN.fullmatch(archive_id) else None
        if entry is None or _safe_local(entry[0]) is None:
            raise _error(404, "archive_expired", "下载包不存在或已过期，请重新打包")
        return FileResponse(entry[0], filename=entry[1], media_type="application/zip", headers=_HEADERS)


class ArchiveRequest(BaseModel):
    ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(min_length=1, max_length=MAX_ARCHIVE_FILES)


def create_download_router(get_workflow_store: Callable, get_transcribe_store: Callable) -> APIRouter:
    manager = DeviceDownloads(get_workflow_store, get_transcribe_store)
    router = APIRouter(prefix="/downloads", dependencies=[Depends(require_auth)])

    @router.get("/files")
    async def files(kind: Literal["all", "video", "audio"] = "all", q: str = Query("", max_length=200),
                    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        catalog = await run_in_threadpool(manager.catalog)
        items = [item.public() for item in catalog.values()]
        items = [item for item in items if (kind == "all" or item["kind"] == kind) and q.casefold().strip() in item["name"].casefold()]
        items.sort(key=lambda item: (item["modified_at"], item["id"]), reverse=True)
        return {"success": True, "data": {"items": items[offset:offset + limit], "total": len(items), "limit": limit,
                                          "offset": offset, "limits": {"max_files": MAX_ARCHIVE_FILES, "max_bytes": MAX_ARCHIVE_BYTES}}}

    @router.get("/files/{item_id}/download")
    async def download(item_id: str):
        return await run_in_threadpool(manager.media_response, item_id)

    @router.post("/archives")
    async def archive(body: ArchiveRequest):
        return {"success": True, "data": await run_in_threadpool(manager.create_archive, body.ids)}

    @router.get("/archives/{archive_id}")
    async def archive_file(archive_id: str):
        return await run_in_threadpool(manager.archive_response, archive_id)

    return router

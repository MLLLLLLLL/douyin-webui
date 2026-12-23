"""Collection adapters used by the durable transcription workflow.

No adapter calls the local HTTP collection endpoints.  The default adapter
uses the collector service objects directly and returns a file-level result,
which is the only contract the workflow runner accepts.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from pathlib import Path
from typing import Callable, Iterable, Optional

from .media_tools import _sanitize_error_text, probe_media
from .models import NoAudioStreamError
from .workflow_models import (
    MEDIA_SUFFIXES,
    CollectionItem,
    CollectionResult,
    ManifestItemStatus,
    TranscribeWorkflow,
)


ProgressCallback = Callable[[dict], None]


class DataSpiderCollectionAdapter:
    """Production adapter around the existing collector primitives.

    ``work_loader`` and ``downloader`` are injectable for unit tests.  The
    default path deliberately invokes ``download_work`` itself so it receives
    the resulting work directory and can validate the expected ``video.mp4``
    file.  Existing ``Data_Spider.spider_*`` methods do not expose that file
    result and therefore cannot prove a download succeeded.
    """

    def __init__(
        self,
        *,
        work_loader: Optional[Callable[[TranscribeWorkflow, threading.Event], Iterable[dict]]] = None,
        downloader: Optional[Callable[[dict, str, str, str], str]] = None,
        media_probe: Callable[[str], dict] = probe_media,
    ):
        self._work_loader = work_loader
        self._downloader = downloader
        self._media_probe = media_probe

    @staticmethod
    def _emit(callback: Optional[ProgressCallback], item: CollectionItem, stage: str) -> None:
        if callback is None:
            return
        callback({
            "item_id": item.item_id,
            "stage": stage,
            "bytes_done": item.size_bytes,
            "bytes_total": item.size_bytes,
            "media_path": item.media_path,
            "error_code": item.error_code,
            "error_message": item.error_message,
        })

    @staticmethod
    def _item_from_work(work: dict) -> CollectionItem:
        work_id = str(work.get("work_id") or work.get("aweme_id") or "")
        return CollectionItem(
            item_id=work_id,
            aweme_id=work_id,
            title=str(work.get("title") or work.get("desc") or ""),
            source_url=str(work.get("work_url") or ""),
        )

    def _load_default_work_infos(
        self, workflow: TranscribeWorkflow, cancel_event: threading.Event
    ) -> Iterable[dict]:
        """Fetch candidate work metadata before the adapter applies its media limit.

        Whether a video is actually transcribable is only known after the
        downloaded file passes the audio-stream probe.  Stopping this metadata
        loop after *N* video records would make a silent first record consume
        the user's quota.  ``collect`` therefore remains the sole place that
        stops downloads after *N* validated media files.
        """
        from services.collect.api import DouyinAPI
        from services.collect.bridge import CurrentBridge
        from services.collect.runtime import init as util_init
        from utils.data_util import handle_work_info

        auth, _ = util_init()
        if workflow.source_type == "single_work":
            source_url = CurrentBridge.resolve_short_url(workflow.source_url)
            if cancel_event.is_set():
                return []
            return [asyncio.run(CurrentBridge.fetch_work_info(source_url, auth.cookie_str))]

        if workflow.source_type != "user_home":
            raise ValueError("unsupported workflow source type")
        normalized = CurrentBridge.normalize_target(workflow.source_url)
        if normalized.get("target_type") != "user":
            raise ValueError("user_home requires a Douyin user URL")
        sec_uid = normalized["sec_uid"]
        limit = int(workflow.max_videos or 0)
        # Keep small limited requests for the first page, but do not treat
        # metadata type as a final audio-capable count (that is determined by
        # the post-download probe in ``collect``).
        page_size = min(30, limit) if limit > 0 else 30

        async def _fetch() -> list[dict]:
            works: list[dict] = []
            cursor = 0
            has_more = True
            async with DouyinAPI(auth.cookie_str) as api:
                profile_response = await api.fetch_user_profile(sec_uid)
                profile = (profile_response or {}).get("user") or {}
                while has_more and not cancel_event.is_set():
                    response = await api.fetch_videos(sec_uid, cursor, page_size)
                    if not isinstance(response, dict) or response.get("error"):
                        raise RuntimeError("unable to fetch user works")
                    raw_items = response.get("aweme_list") or []
                    for raw in raw_items:
                        if cancel_event.is_set():
                            break
                        author = raw.get("author")
                        if isinstance(author, dict):
                            author.update(profile)
                        try:
                            work = handle_work_info(raw)
                        except Exception:
                            # Preserve malformed records as failed item inputs;
                            # the caller creates an observable manifest failure.
                            works.append({"work_id": raw.get("aweme_id", ""), "_metadata_error": True})
                            continue
                        works.append(work)
                    has_more = bool(response.get("has_more"))
                    next_cursor = response.get("max_cursor", 0)
                    if has_more and next_cursor == cursor:
                        break
                    cursor = next_cursor
            return works

        return asyncio.run(_fetch())

    def _download(
        self,
        work: dict,
        media_root: Path,
        quality: str,
    ) -> str:
        if self._downloader is not None:
            return self._downloader(work, str(media_root), "media-video", quality)
        from utils.data_util import download_work

        return download_work(work, str(media_root), "media-video", video_quality=quality)

    def collect(
        self,
        workflow: TranscribeWorkflow,
        cancel_event: threading.Event,
        on_item_progress: Optional[ProgressCallback] = None,
    ) -> CollectionResult:
        media_root = Path(workflow.download_dir).resolve() / "media_datas"
        media_root.mkdir(parents=True, exist_ok=True)
        reuse_items = dict((workflow.checkpoint or {}).get("reuse_items") or {})
        source = self._work_loader or self._load_default_work_infos
        result = CollectionResult()
        seen: set[str] = set()
        # The quota counts files that really passed media validation.  Image
        # notes, failed downloads and silent/no-audio videos must not consume
        # a homepage's requested number of transcribable works.
        max_videos = int(workflow.max_videos or 0) if workflow.source_type == "user_home" else 0
        validated_video_count = 0
        try:
            works = source(workflow, cancel_event)
            if inspect.isawaitable(works):
                works = asyncio.run(works)
            for work in works or []:
                if cancel_event.is_set():
                    result.cancelled = True
                    break
                item = self._item_from_work(work)
                if not item.item_id or item.item_id in seen:
                    continue
                seen.add(item.item_id)
                if max_videos > 0 and validated_video_count >= max_videos:
                    # Do not start a fourth viable download merely because a
                    # service-layer iterator returned more metadata than its
                    # own page limit.  This is also the last line of defence
                    # for injectable collection services.
                    break
                result.discovered_count += 1
                self._emit(on_item_progress, item, ManifestItemStatus.DISCOVERED.value)

                if work.get("_metadata_error"):
                    item.status = ManifestItemStatus.FAILED.value
                    item.error_code = "metadata_invalid"
                    item.error_message = "unable to normalize work metadata"
                    result.items.append(item)
                    self._emit(on_item_progress, item, ManifestItemStatus.FAILED.value)
                    if workflow.failure_policy == "stop":
                        break
                    continue

                # A retry must not re-download already validated media from
                # this workflow.  Perform this before inspecting fresh work
                # metadata: a deleted/changed remote work must not overwrite
                # a manifest entry that already points at a valid local file.
                reusable_path = reuse_items.get(item.item_id)
                if reusable_path:
                    try:
                        root = Path(workflow.download_dir).resolve()
                        candidate = (root / reusable_path).resolve()
                        candidate.relative_to(root)
                        if candidate.suffix.lower() not in MEDIA_SUFFIXES:
                            raise RuntimeError("reusable media extension is unsupported")
                        if not candidate.is_file() or candidate.stat().st_size <= 0:
                            raise RuntimeError("reusable media file is missing")
                        details = self._media_probe(str(candidate))
                        if not details.get("has_audio"):
                            raise RuntimeError("reusable media has no audio stream")
                        item.status = ManifestItemStatus.DOWNLOADED.value
                        item.media_path = str(candidate)
                        item.size_bytes = int(details.get("size") or candidate.stat().st_size)
                        item.duration_sec = details.get("duration")
                        result.items.append(item)
                        validated_video_count += 1
                        self._emit(on_item_progress, item, item.status)
                        continue
                    except Exception:
                        # A stale manifest entry is retried as a normal
                        # download and will surface a file-level failure.
                        pass
                if work.get("work_type") != "视频":
                    item.status = ManifestItemStatus.SKIPPED.value
                    item.error_code = "unsupported_media_type"
                    item.error_message = "only video works can enter audio transcription"
                    result.items.append(item)
                    self._emit(on_item_progress, item, ManifestItemStatus.SKIPPED.value)
                    continue

                item.status = ManifestItemStatus.DOWNLOADING.value
                self._emit(on_item_progress, item, ManifestItemStatus.DOWNLOADING.value)
                try:
                    work_dir = Path(self._download(work, media_root, workflow.video_quality))
                    media_path = (work_dir / "video.mp4").resolve()
                    # Never trust a downloader's returned directory alone.
                    if not media_path.is_file() or media_path.stat().st_size <= 0:
                        raise RuntimeError("video file was not created")
                    details = self._media_probe(str(media_path))
                    if not details.get("has_audio"):
                        item.status = ManifestItemStatus.SKIPPED.value
                        item.error_code = "no_audio_stream"
                        item.error_message = "video has no audio stream"
                    else:
                        item.status = ManifestItemStatus.DOWNLOADED.value
                        item.media_path = str(media_path)
                        item.size_bytes = int(details.get("size") or media_path.stat().st_size)
                        item.duration_sec = details.get("duration")
                except NoAudioStreamError as exc:
                    item.status = ManifestItemStatus.SKIPPED.value
                    item.error_code = "no_audio_stream"
                    item.error_message = _sanitize_error_text(str(exc))[:300]
                except Exception as exc:
                    item.status = ManifestItemStatus.FAILED.value
                    item.error_code = "download_or_media_validation_failed"
                    item.error_message = _sanitize_error_text(str(exc))[:300]
                result.items.append(item)
                self._emit(on_item_progress, item, item.status)
                if item.status == ManifestItemStatus.DOWNLOADED.value:
                    validated_video_count += 1
                if item.status == ManifestItemStatus.FAILED.value and workflow.failure_policy == "stop":
                    break
        except Exception as exc:
            result.error_code = "collection_failed"
            result.error_message = _sanitize_error_text(str(exc))[:300]
        result.cancelled = result.cancelled or cancel_event.is_set()
        return result

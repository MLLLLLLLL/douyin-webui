# coding=utf-8
"""T2：确定性下载错误（4xx/超限/URL 校验）不得中止整批媒体下载。"""
from __future__ import annotations

import asyncio

from contextlib import asynccontextmanager

import httpx
import pytest

from services.collect.downloader import MediaDownloader, _UnrecoverableDownloadError
from services.collect.errors import TaskCancelledError

BAD = "https://img.example.com/bad.jpg"
GOOD_A = "https://img.example.com/a.jpg"
GOOD_C = "https://img.example.com/c.jpg"


def _downloader(tmp_path) -> MediaDownloader:
    return MediaDownloader(upload_dir=str(tmp_path / "media"))


def test_download_uses_readable_name_hint(tmp_path, monkeypatch):
    dl = _downloader(tmp_path)

    async def get_client():
        return None

    @asynccontextmanager
    async def stream(*args):
        yield httpx.Response(200, content=b"video", headers={"content-length": "5"})

    monkeypatch.setattr(dl, "_get_client", get_client)
    monkeypatch.setattr(dl, "_stream_safe", stream)

    result = asyncio.run(dl.download("https://example.invalid/video.mp4", "videos",
                                     max_retries=0, name_hint="7323_video"))

    assert result == "7323_video.mp4"
    assert (tmp_path / "media" / "videos" / "7323_video.mp4").read_bytes() == b"video"


async def _fake_download(url, subdir="images", timeout=30.0, max_retries=2, year_month=None, should_cancel=None, name_hint=None):
    if url == BAD:
        raise _UnrecoverableDownloadError(f"HTTP客户端错误 [403]: {url}")
    return "abc123.jpg"


def test_download_first_valid_falls_back_to_next_mirror(tmp_path, monkeypatch):
    dl = _downloader(tmp_path)
    calls = []

    async def recording_download(url, *args, **kwargs):
        calls.append(url)
        return await _fake_download(url, *args, **kwargs)

    monkeypatch.setattr(dl, "download", recording_download)

    result = asyncio.run(dl.download_first_valid([BAD, GOOD_A]))

    assert result == "abc123.jpg"
    assert calls == [BAD, GOOD_A]


def test_download_first_valid_returns_none_when_all_mirrors_unrecoverable(tmp_path, monkeypatch):
    dl = _downloader(tmp_path)

    async def always_bad(url, *args, **kwargs):
        raise _UnrecoverableDownloadError(f"HTTP客户端错误 [404]: {url}")

    monkeypatch.setattr(dl, "download", always_bad)

    assert asyncio.run(dl.download_first_valid([BAD, GOOD_A])) is None


def test_download_items_media_isolates_item_failure(tmp_path, monkeypatch):
    dl = _downloader(tmp_path)
    hints = []

    async def fake_download_field(value, folder, year_month=None, video_quality="auto", should_cancel=None, name_hint=None):
        hints.append(name_hint)
        if BAD in value:
            raise _UnrecoverableDownloadError("媒体文件过大: 999 > 1")
        return "['ok.jpg']"

    monkeypatch.setattr(dl, "download_field", fake_download_field)
    items = [
        {"cid": "a", "image_list": f"['{GOOD_A}']"},
        {"cid": "b", "image_list": f"['{BAD}']"},
        {"cid": "c", "image_list": f"['{GOOD_C}']"},
    ]

    result = asyncio.run(dl.download_items_media(items, "cid", {"image_list": "images"}, {"image_list": True}))

    assert set(result["updates"]) == {"a", "c"}
    assert result["updates"]["a"] == {"image_list": "['ok.jpg']"}
    assert result["stats"]["image_list"] == 2
    assert result["stats"]["failed"] == 1
    assert result["failed"] == [{"id": "b", "field": "image_list", "error": "媒体文件过大: 999 > 1"}]
    assert hints == ["a_image_list", "b_image_list", "c_image_list"]


def test_download_items_media_still_propagates_cancellation(tmp_path, monkeypatch):
    dl = _downloader(tmp_path)

    async def cancelled(*args, **kwargs):
        raise TaskCancelledError("任务已被用户停止")

    monkeypatch.setattr(dl, "download_field", cancelled)

    with pytest.raises(TaskCancelledError):
        asyncio.run(dl.download_items_media(
            [{"cid": "a", "image_list": f"['{GOOD_A}']"}], "cid", {"image_list": "images"}, {"image_list": True},
        ))


def test_download_avatars_stickers_isolates_failure(tmp_path, monkeypatch):
    dl = _downloader(tmp_path)
    monkeypatch.setattr(dl, "download", _fake_download)
    items = [
        {"cid": "a", "user_avatar": GOOD_A},
        {"cid": "b", "user_avatar": BAD},
    ]

    result = asyncio.run(dl.download_avatars_stickers(items, "cid", {"avatars": True, "stickers": False}))

    assert result["updates"] == {"a": {"user_avatar": "abc123.jpg"}}
    assert result["stats"]["avatars"] == 1
    assert result["stats"]["failed"] == 1

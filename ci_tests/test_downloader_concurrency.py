# coding: utf-8
"""媒体主下载循环的并发与结果聚合测试。"""

from __future__ import annotations

import asyncio
import time

from services.collect.downloader import MediaDownloader


def test_download_items_media_runs_fields_concurrently_within_semaphore(tmp_path, monkeypatch):
    downloader = MediaDownloader(upload_dir=str(tmp_path), max_workers=3)
    active = 0
    peak = 0

    async def fake_download_field(value, folder, year_month=None, **kwargs):
        nonlocal active, peak
        async with downloader._semaphore:
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.01)
                return f"{folder}/{value}.bin"
            finally:
                active -= 1

    monkeypatch.setattr(downloader, "download_field", fake_download_field)
    items = [{"cid": str(index), "image_list": f"url{index}"} for index in range(30)]

    started = time.perf_counter()
    result = asyncio.run(downloader.download_items_media(
        items, "cid", {"image_list": "images"}, {"image_list": True}
    ))
    elapsed = time.perf_counter() - started

    assert result["stats"]["image_list"] == 30
    assert result["stats"]["failed"] == 0
    assert len(result["updates"]) == 30
    assert peak > 1
    assert peak <= 3
    # 串行至少 30 × 10ms；并发 3 路应明显低于该下界。
    assert elapsed < 0.2

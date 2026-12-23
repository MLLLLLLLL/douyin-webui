# coding: utf-8
"""同步媒体下载的 SSRF 防护回归。"""

from __future__ import annotations

import pytest

from utils import data_util


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x.jpg",
        "http://10.0.0.1/x.jpg",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/x.jpg",
        "file:///etc/passwd",
        "https://user:pass@example.com/x.jpg",
        "http://example.com:8080/x.jpg",
    ],
)
def test_download_media_rejects_unsafe_urls_before_network(tmp_path, monkeypatch, url):
    calls: list[tuple] = []
    monkeypatch.setattr(data_util.requests, "get", lambda *args, **kwargs: calls.append((args, kwargs)))

    with pytest.raises(RuntimeError):
        data_util.download_media(str(tmp_path), "x", url, "image")

    assert calls == []

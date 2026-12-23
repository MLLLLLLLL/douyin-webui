# coding: utf-8
"""媒体 URL 提取与业务状态码的属性/回归测试。"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from services.collect.api import _api_status_code
from utils.data_util import _first_media_url, handle_work_info
from utils.video_quality import first_url


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({}, None),
        ({"status_code": None}, None),
        ({"status_code": 0}, 0),
        ({"status_code": "0"}, 0),
        ({"status_code": "abc"}, -1),
        ({"status_code": {}}, -1),
        ({"status_code": []}, -1),
    ],
)
def test_api_status_code_never_treats_malformed_as_success(payload, expected):
    assert _api_status_code(payload) == expected


@settings(max_examples=100, deadline=None)
@given(st.lists(st.one_of(st.none(), st.text(max_size=10), st.integers()), max_size=8))
def test_first_media_url_ignores_non_strings(values):
    result = _first_media_url({"url_list": values})
    expected = next((value for value in values if isinstance(value, str) and value.strip()), "")
    assert result == expected
    assert result != "None"


def test_first_media_url_prefers_first_non_empty_string():
    assert _first_media_url({"url_list": [None, "", "https://cdn/a.jpg", "https://cdn/b.jpg"]}) == "https://cdn/a.jpg"
    assert _first_media_url("https://cdn/direct.jpg") == "https://cdn/direct.jpg"
    assert _first_media_url(None) == ""
    assert _first_media_url({"url_list": "not-a-list"}) == ""


def test_video_quality_first_url_never_stringifies_none():
    assert first_url({"url_list": [None]}) == ""
    assert first_url({"url_list": [None, "https://cdn/a.mp4"]}) == "https://cdn/a.mp4"
    assert first_url({"url": None}) == ""
    assert first_url(123) == ""


def test_handle_work_info_does_not_emit_none_pseudo_urls():
    data = {
        "aweme_id": "7123456789012345678",
        "desc": "标题",
        "create_time": 1700000000,
        "author": {
            "sec_uid": "MS4wLjABAAAA",
            "nickname": "用户",
            "signature": "",
            "avatar_thumb": {"url_list": [None]},
        },
        "video": {
            "cover": {"url_list": [None]},
            "play_addr": {"url_list": [None]},
        },
        "statistics": {
            "digg_count": 0,
            "comment_count": 0,
            "collect_count": 0,
            "share_count": 0,
        },
        "images": [],
        "text_extra": [],
    }

    result = handle_work_info(data)

    for field in ("author_avatar", "video_cover", "video_addr"):
        assert result[field] == ""
        assert result[field] != "None"

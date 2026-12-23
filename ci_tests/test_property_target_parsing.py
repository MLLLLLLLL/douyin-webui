# coding: utf-8
"""目标 URL 解析的大小写与分享文案属性测试。"""

from __future__ import annotations

import pytest

from services.collect.bridge import CurrentBridge
from utils.collect_session import normalize_target as normalize_session_target


@pytest.mark.parametrize(
    "text",
    [
        "HTTPS://WWW.DOUYIN.COM/USER/MS4wLjABAAAA",
        "复制 HTTPS://WWW.DOUYIN.COM/USER/MS4wLjABAAAA 打开抖音",
        "https://WWW.DOUYIN.COM/User/MS4wLjABAAAA?from=share",
    ],
)
def test_uppercase_user_urls_are_recognized(text):
    result = CurrentBridge.normalize_target(text)
    assert result["target_type"] == "user"
    assert result["sec_uid"] == "MS4wLjABAAAA"


@pytest.mark.parametrize(
    "text,aweme_id",
    [
        ("HTTPS://WWW.DOUYIN.COM/VIDEO/7123456789012345678", "7123456789012345678"),
        ("https://www.douyin.com/note/7123456789012345678", "7123456789012345678"),
        ("https://www.douyin.com/?MODAL_ID=7123456789012345678", "7123456789012345678"),
    ],
)
def test_uppercase_work_urls_are_recognized(text, aweme_id):
    result = CurrentBridge.normalize_target(text)
    assert result["target_type"] == "work"
    assert result["aweme_id"] == aweme_id


def test_session_target_accepts_uppercase_scheme():
    value = "HTTPS://WWW.DOUYIN.COM/USER/MS4wLjABAAAA"
    assert normalize_session_target(value) == value


def test_unknown_target_is_rejected():
    with pytest.raises(ValueError):
        CurrentBridge.normalize_target("这不是一个抖音链接")

# coding=utf-8
"""抖音字段语义归一的回归用例。"""

from __future__ import annotations

import pytest

from utils.douyin_fields import gender_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, "未知"),
        (1, "男"),
        (2, "女"),
        ("1", "男"),
        ("2", "女"),
        (None, "未知"),
        ("", "未知"),
        ("未知", "未知"),
        (3, "未知"),
        (-1, "未知"),
    ],
)
def test_gender_text_follows_douyin_enum(raw, expected):
    """0=未知、1=男、2=女；其余输入一律未知。"""
    assert gender_text(raw) == expected

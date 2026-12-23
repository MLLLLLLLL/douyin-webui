# coding: utf-8
"""存储 ID 精度与跨批次去重的属性/回归测试。"""

from __future__ import annotations

from hypothesis import given, settings, strategies as st

from services.collect.services.storage import StorageManager


@settings(max_examples=200, deadline=None)
@given(st.integers(min_value=0, max_value=10 ** 20))
def test_numeric_string_id_is_converted_exactly(value):
    # 回归：int(float("19位数字")) 会丢精度，字符串必须直接 int()。
    assert StorageManager._normalize_id(None, str(value), int) == value


def test_float_coercion_would_lose_precision():
    raw = "9007199254740993"
    assert int(float(raw)) != int(raw)
    assert StorageManager._normalize_id(None, raw, int) == int(raw)


def test_string_sample_type_preserves_value():
    assert StorageManager._normalize_id(None, 123, str) == "123"
    assert StorageManager._normalize_id(None, "abc", int) == "abc"
    assert StorageManager._normalize_id(None, None, int) is None


def test_save_dedupes_across_batches_with_large_ids(isolated_collect_env):
    manager = StorageManager("test_sec_uid", "video", "videos", "aweme_id", "videos.csv")
    ids = [9007199254740993, 9007199254740995]
    items = [{"aweme_id": value, "sec_uid": "test_sec_uid", "desc": "测试"} for value in ids]

    first = manager.save(items)
    second = manager.save(items)

    assert first["db"] == 2
    assert second["db"] == 0
    assert first.get("failed", 0) == 0

    rows = manager.db.query("SELECT aweme_id FROM videos ORDER BY aweme_id")
    assert [int(row["aweme_id"]) for row in rows] == ids

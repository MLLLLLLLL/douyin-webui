# coding=utf-8
"""T1：作品链接目标（只有 comments、没有 videos 记录）也能取到需要采回复的评论。"""
from __future__ import annotations

import asyncio
from unittest import mock

from services.collect.services.storage import StorageManager

AWEME = "7300000000000000001"
OTHER_AWEME = "7300000000000000002"


def _comment_storage() -> StorageManager:
    return StorageManager(
        sec_uid="test_sec_uid",
        data_type="comment",
        table_name="comments",
        id_field="cid",
        csv_filename="comments.csv",
    )


def _comment(cid: str, aweme_id: str, reply_total: int) -> dict:
    return {"aweme_id": aweme_id, "cid": cid, "text": f"text-{cid}", "reply_comment_total": reply_total}


def test_get_comment_ids_by_aweme_ids_does_not_need_videos_row(isolated_collect_env):
    sm = _comment_storage()
    # 只写 comments，不写 videos —— 作品链接目标（_collect_one_work）的真实状态
    sm.db.insert_many("comments", [
        _comment("1001", AWEME, 3),
        _comment("1002", AWEME, 1),
        _comment("1003", AWEME, 0),          # 没有回复，不应返回
        _comment("2001", OTHER_AWEME, 5),    # 其他作品，不应返回
    ])

    rows = sm.get_comment_ids("db", aweme_ids=[AWEME])

    assert sorted(str(row["cid"]) for row in rows) == ["1001", "1002"]
    assert {str(row["aweme_id"]) for row in rows} == {AWEME}


def test_get_comment_ids_without_aweme_ids_keeps_legacy_join_behaviour(isolated_collect_env):
    sm = _comment_storage()
    sm.db.insert_many("comments", [_comment("1001", AWEME, 3)])

    # 不传 aweme_ids 且没有 videos 记录：保持旧行为（JOIN videos 为空）
    assert sm.get_comment_ids("db") == []


def test_get_comment_ids_csv_by_aweme_ids(isolated_collect_env):
    sm = _comment_storage()
    # save() 双写：CSV 落在 <csv_dir>/unknown/<aweme_id>/comments_*.csv（发布时间未知）
    sm.save([_comment("1001", AWEME, 2), _comment("1002", AWEME, 0)], aweme_id=AWEME)

    rows = sm.get_comment_ids("csv", aweme_ids=[AWEME])

    assert [row["cid"] for row in rows] == ["1001"]
    assert rows[0]["aweme_id"] == AWEME
    assert sm.get_comment_ids("csv") == []   # 无 videos_*.csv → 旧路径仍为空


def test_save_to_db_reports_real_new_count_without_videos_row(isolated_collect_env):
    first = _comment_storage().save([_comment("1001", AWEME, 1)], aweme_id=AWEME)
    assert first["db"] == 1
    assert first["db_ids"] == {"1001"}

    # 新实例（无缓存）再保存 1 旧 + 1 新：DB 侧只能报 1 条新增
    second = _comment_storage().save(
        [_comment("1001", AWEME, 1), _comment("1002", AWEME, 1)], aweme_id=AWEME,
    )
    assert second["db"] == 1
    assert second["db_ids"] == {"1002"}      # 修复前为 {"1001", "1002"}（虚高）
    assert second["csv_ids"] == {"1002"}


def test_reply_service_passes_aweme_ids_to_comment_storage(tmp_path):
    from services.collect.services.reply_service import ReplyService

    with mock.patch(
        "services.collect.services.base_service.StorageManager",
        return_value=mock.MagicMock(data_dir=str(tmp_path)),
    ), mock.patch("services.collect.services.base_service.CollectConfig"), \
            mock.patch("services.collect.services.base_service.DouyinAPI"):
        svc = ReplyService("test_sec_uid", "cookie")

    comment_storage = mock.MagicMock()
    comment_storage.get_comment_ids.return_value = []
    with mock.patch("services.collect.services.reply_service.StorageManager", return_value=comment_storage):
        result = asyncio.run(svc.run(source="db", aweme_ids=[7300000000000000001]))

    comment_storage.get_comment_ids.assert_called_once_with(
        "db", video_limit=0, aweme_ids=["7300000000000000001"],
    )
    assert result == {"total": 0, "new": 0, "comments": 0}

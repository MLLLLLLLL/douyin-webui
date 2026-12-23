# coding=utf-8
"""T6：profiles 表按 sec_uid upsert，用户资料每次采集都能刷新。"""
from __future__ import annotations

import pytest

from services.collect.database import SQLiteDatabase
from services.collect.services.storage import StorageManager

SEC_UID = "test_sec_uid"


def _profile_storage() -> StorageManager:
    return StorageManager(
        sec_uid=SEC_UID,
        data_type="profile",
        table_name="profiles",
        id_field="sec_uid",
        csv_filename="profiles.csv",
    )


def _profile(**overrides) -> dict:
    base = {
        "sec_uid": SEC_UID,
        "nickname": "旧昵称",
        "signature": "old",
        "follower_count": 10,
        "updated_at": "2026-09-01 00:00:00",
    }
    base.update(overrides)
    return base


def test_sqlite_upsert_many_updates_on_conflict(isolated_collect_env):
    db = SQLiteDatabase(db_path=str(isolated_collect_env / "datas" / "sqlite" / "douyin.db"))

    assert db.upsert_many("profiles", [{"sec_uid": "u1", "nickname": "a"}], "sec_uid") == 1
    assert db.upsert_many(
        "profiles", [{"sec_uid": "u1", "nickname": "b"}, {"sec_uid": "u2", "nickname": "c"}], "sec_uid",
    ) == 2

    rows = {row["sec_uid"]: row["nickname"] for row in db.query("SELECT sec_uid, nickname FROM profiles")}
    assert rows == {"u1": "b", "u2": "c"}


def test_sqlite_upsert_many_rejects_unknown_table_or_field(isolated_collect_env):
    db = SQLiteDatabase(db_path=str(isolated_collect_env / "datas" / "sqlite" / "douyin.db"))

    with pytest.raises(ValueError):
        db.upsert_many("not_a_table", [{"sec_uid": "x"}], "sec_uid")
    with pytest.raises(ValueError):
        db.upsert_many("profiles", [{"sec_uid": "x"}], "nickname")


def test_profile_save_refreshes_existing_row(isolated_collect_env):
    first = _profile_storage().save([_profile()])
    assert first["db"] == 1
    assert first["db_ids"] == {SEC_UID}

    # 新实例（模拟第二次采集）：同一 sec_uid 的新资料必须覆盖旧值
    second = _profile_storage().save([
        _profile(nickname="新昵称", signature="new", follower_count=99, updated_at="2026-09-11 00:00:00"),
    ])
    assert second["db"] == 1                 # 修复前为 0（已存在则跳过）
    assert second["db_ids"] == {SEC_UID}
    assert second["failed"] == 0

    db = _profile_storage().db
    row = db.query_one(
        "SELECT nickname, signature, follower_count, updated_at FROM profiles WHERE sec_uid = ?", (SEC_UID,),
    )
    assert row == {
        "nickname": "新昵称", "signature": "new", "follower_count": 99, "updated_at": "2026-09-11 00:00:00",
    }
    assert db.query_one("SELECT COUNT(*) AS n FROM profiles", ())["n"] == 1

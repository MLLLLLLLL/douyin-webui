# coding=utf-8
"""T5：连接池为空时应立即新建连接，而不是先阻塞 timeout（原实现冷启动首连卡 5 秒）。"""
from __future__ import annotations

import time

from services.collect.database import SQLiteDatabase


def test_sqlite_cold_start_and_pool_growth_do_not_block(isolated_collect_env):
    db_path = str(isolated_collect_env / "datas" / "sqlite" / "pool_test.db")

    started = time.perf_counter()
    db = SQLiteDatabase(db_path=db_path)          # __init__ 内建表需要取一次连接
    assert time.perf_counter() - started < 1.0    # 修复前 ≈ 5.0s

    held = []
    try:
        for _ in range(db._max_connections):      # 池初始为空：每次都应立即新建
            t0 = time.perf_counter()
            conn = db._get_connection()
            assert conn is not None
            assert time.perf_counter() - t0 < 1.0  # 修复前每次 ≈ 5.0s
            held.append(conn)

        # 已达上限且池空：等待 timeout 后返回 None，不会创建第 6 个连接
        t1 = time.perf_counter()
        assert db._get_connection(timeout=0.2) is None
        waited = time.perf_counter() - t1
        assert 0.15 <= waited < 2.0
        assert db._created_connections == db._max_connections
    finally:
        for conn in held:
            db._release_connection(conn)


def test_sqlite_reuses_released_connection_first(isolated_collect_env):
    db_path = str(isolated_collect_env / "datas" / "sqlite" / "pool_reuse.db")
    db = SQLiteDatabase(db_path=db_path)

    first = db._get_connection()
    db._release_connection(first)
    created_before = db._created_connections

    again = db._get_connection()
    try:
        assert again is first                      # 池里有连接时直接复用，不新建
        assert db._created_connections == created_before
    finally:
        db._release_connection(again)

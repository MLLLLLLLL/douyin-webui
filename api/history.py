# coding=utf-8
"""历史记录路由：操作日志查询、详情、数据溯源、统计与软删除。"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException, Query

from utils.auth import require_auth
from utils.error_handling import safe_http_error

from api.common import format_summary

router = APIRouter()


async def _history_db_call(fn, *args, **kwargs):
    """将 HistoryDatabase 操作放到线程池执行，连接在线程内 finally 释放。

    线程池线程长驻复用，线程局部连接不会随线程退出自动回收；统一走本函数
    保证每次查询结束即释放句柄（fn 内多次操作仍共享同一连接）。保留
    db.<method>(...) 的调用形态，不改动 HistoryDatabase 既有 API 签名。
    """
    from services.history_db import HistoryDatabase

    db = HistoryDatabase()
    return await asyncio.to_thread(db.run_in_worker, fn, *args, **kwargs)


@router.get("/history/operations")
async def api_history_list(
    mode: str = Query("all", max_length=20),
    status: str = Query("all", max_length=20),
    date_from: str = Query("", max_length=30),
    date_to: str = Query("", max_length=30),
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        # SQLite 查询放线程池，避免阻塞事件循环；连接在线程内释放
        result = await _history_db_call(
            db.list_operations,
            mode=mode, status=status,
            date_from=date_from or None,
            date_to=date_to or None,
            q=q or None,
            page=page, page_size=page_size,
        )
        return format_summary(result, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="history-list")


@router.get("/history/operations/{operation_id}")
async def api_history_detail(
    operation_id: str,
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        op = await _history_db_call(db.get_operation, operation_id)
        if not op:
            raise HTTPException(status_code=404, detail="操作记录不存在")
        items = await _history_db_call(db.get_operation_items, operation_id)
        return format_summary({"operation": op, "items": items}, time.time() - t0)
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="history-detail")


@router.get("/history/data-trail")
async def api_history_data_trail(
    data_type: str = Query(..., pattern="^(work|user|comment)$"),
    data_id: str = Query(..., min_length=1, max_length=200),
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        trail = await _history_db_call(db.get_data_trail, data_type, data_id)
        return format_summary({"data_type": data_type, "data_id": data_id, "trail": trail}, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="history-trail")


@router.get("/history/stats")
async def api_history_stats(_auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        stats = await _history_db_call(db.get_stats)
        return format_summary(stats, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="history-stats")


@router.delete("/history/operations/{operation_id}")
async def api_history_delete(
    operation_id: str,
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        op = await _history_db_call(db.get_operation, operation_id)
        if not op:
            raise HTTPException(status_code=404, detail="操作记录不存在")
        await _history_db_call(db.soft_delete_operation, operation_id)
        return format_summary({"deleted": True, "operation_id": operation_id}, time.time() - t0)
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="history-delete")

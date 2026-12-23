# coding=utf-8
"""数据抓取与采集进度路由：单作品、用户主页、关键词搜索、深度采集与进度管理。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from utils.auth import require_auth
from services.collect.runtime import init as util_init
from utils.error_handling import safe_client_error, safe_http_error

from services.collect import progress_registry
from services.collect.helpers import build_save_choice

from api.common import content_disposition as _content_disposition
from api.common import format_summary, resolve_output_dir

router = APIRouter()


# ——— startup cleanup: mark interrupted tasks from previous run ———
# ——————————————————————————————————————————
# Data models
# ——————————————————————————————————————————

class SingleWorkRequest(BaseModel):
    work_url: str = Field(..., min_length=1, max_length=2048, description="抖音作品链接")
    save_media: bool = True
    save_excel: bool = True
    save_unified: bool = False
    video_quality: str = Field("auto", max_length=20)
    output_dir: str = Field("", max_length=500)

class UserWorksRequest(BaseModel):
    user_url: str = Field(..., min_length=1, max_length=2048, description="抖音用户主页链接")
    save_media: bool = False
    save_excel: bool = True
    save_unified: bool = False
    video_quality: str = Field("auto", max_length=20)
    output_dir: str = Field("", max_length=500)

class SearchWorksRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500, description="搜索关键词")
    require_num: int = Field(20, ge=1, le=500, description="需要采集的作品数量(1-500)")
    sort_type: str = Field("0", max_length=10)
    publish_time: str = Field("0", max_length=10)
    filter_duration: str = Field("", max_length=20)
    search_range: str = Field("", max_length=20)
    content_type: str = Field("", max_length=20)
    save_media: bool = False
    save_excel: bool = True
    save_unified: bool = False
    video_quality: str = Field("auto", max_length=20)
    output_dir: str = Field("", max_length=500)


class DeepCollectRequest(BaseModel):
    targets: list[str] = Field(..., max_length=50, description="用户主页链接列表(一行一个，最多50个)")
    crawl_profile: bool = True
    crawl_posts: bool = True
    crawl_comments: bool = False
    crawl_replies: bool = False
    save_media: bool = False
    video_quality: str = Field("auto", max_length=20)
    output_dir: str = Field("", max_length=500)
    posts_limit: int = Field(0, ge=0, le=2000, description="作品数量上限(0=全部)")
    page_size: int = Field(30, ge=1, le=100, description="作品列表分页大小")
    request_delay: float = Field(1.0, ge=0, le=10, description="请求间隔秒数")
    comment_page_size: int = Field(50, ge=1, le=100, description="评论分页大小")
    reply_concurrency: int = Field(3, ge=1, le=10, description="回复采集并发数")


def _single_work_excel_name(work_url: str) -> str:
    """从作品链接提取文件名段并净化：拒绝路径语法，回退为 single_work。

    仅取 URL 最后一段（去掉查询串）作为 aweme_id 候选；显式拒绝
    ``\\``、``/``、``..`` 等路径穿越字符，再用 safe_output_filename 兜底净化。
    """
    from main import safe_output_filename

    raw = (work_url or "").split("/")[-1].split("?")[0] or ""
    if "\\" in raw or "/" in raw or ".." in raw:
        raise HTTPException(status_code=400, detail="作品链接中的文件名段不合法")
    return safe_output_filename(raw, fallback="single_work")






@router.post("/data/fetch-single")
async def api_fetch_single(req: SingleWorkRequest, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from main import Data_Spider
        from services.collect.bridge import CurrentBridge
        auth, base_path = util_init()
        output_dir = resolve_output_dir(req.output_dir, "Downloads/single")
        base_path = {"media": os.path.join(output_dir, "media_datas"),
                     "excel": os.path.join(output_dir, "excel_datas")}
        for p in base_path.values():
            os.makedirs(p, exist_ok=True)

        spider = Data_Spider()
        save_choice = build_save_choice(req.save_media, req.save_excel)
        # 短链解析是同步网络请求（最多 15 s/跳），放到线程池，不阻塞事件循环
        work_url = await asyncio.to_thread(CurrentBridge.resolve_short_url, req.work_url)
        excel_name = _single_work_excel_name(work_url)

        cid = progress_registry.progress_id("single")
        progress_registry.register(cid, "single", work_url, total_items=1)

        result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: progress_registry.run_with_progress(
                cid,
                lambda: spider.spider_some_work(
                    auth, [work_url], base_path,
                    save_choice, excel_name=excel_name,
                    export_unified=req.save_unified,
                    video_quality=req.video_quality,
                    should_cancel=lambda: progress_registry.cancel_requested(cid),
                ),
            )
        )
        count = len(result or [])
        cancelled = progress_registry.cancel_requested(cid)
        progress_registry.update(cid, status="cancelled" if cancelled else "completed", progress=100,
                        message=(f"已取消，已完成 {count} 个作品" if cancelled else f"完成，共 {count} 个作品"),
                        items_found=count, items_downloaded=count)
        return format_summary({
            "status": "cancelled" if cancelled else "completed",
            "output_dir": output_dir,
            "media_dir": base_path["media"],
            "excel_dir": base_path["excel"],
            "works": result or []
        }, time.time() - t0)
    except ValueError as e:
        if 'cid' in dir() and cid:
            progress_registry.update(cid, status="error", message="采集失败")
        raise safe_client_error(e, public_message="采集失败", context="fetch-single")
    except Exception as e:
        if 'cid' in dir() and cid:
            progress_registry.update(cid, status="error", message="采集失败")
        raise safe_http_error(e, context="fetch-single")


@router.post("/data/fetch-user")
async def api_fetch_user(req: UserWorksRequest, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from main import Data_Spider
        from services.collect.bridge import CurrentBridge
        auth, base_path = util_init()
        output_dir = resolve_output_dir(req.output_dir, "Downloads/user")
        base_path = {"media": os.path.join(output_dir, "media_datas"),
                     "excel": os.path.join(output_dir, "excel_datas")}
        for p in base_path.values():
            os.makedirs(p, exist_ok=True)

        spider = Data_Spider()
        save_choice = build_save_choice(req.save_media, req.save_excel)
        user_url = await asyncio.to_thread(CurrentBridge.normalize_user_url, req.user_url)

        cid = progress_registry.progress_id("user")
        progress_registry.register(cid, "user", user_url, total_items=0)

        # 预获取用户作品总数，让进度条在采集前就知道总量
        try:
            sec_uid = user_url.rstrip('/').split('/user/')[-1].split('?')[0]
            if sec_uid and auth.cookie_str:
                from services.collect.api import DouyinAPI
                async with DouyinAPI(auth.cookie_str) as api:
                    profile = await api.fetch_user_profile(sec_uid)
                    aweme_count = (profile.get("user", {}) or {}).get("aweme_count", 0)
                    if aweme_count:
                        progress_registry.update(cid, total_items=aweme_count)
        except Exception:
            pass

        result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: progress_registry.run_with_progress(
                cid,
                lambda: spider.spider_user_all_work(
                    auth, user_url, base_path,
                    save_choice, export_unified=req.save_unified,
                    video_quality=req.video_quality,
                    should_cancel=lambda: progress_registry.cancel_requested(cid),
                ),
            )
        )
        count = len(result or [])
        cancelled = progress_registry.cancel_requested(cid)
        progress_registry.update(cid, status="cancelled" if cancelled else "completed", progress=100,
                        message=(f"已取消，已完成 {count} 个作品" if cancelled else f"完成，共 {count} 个作品"),
                        items_found=count, items_downloaded=count,
                        total_items=count)
        return format_summary({
            "status": "cancelled" if cancelled else "completed",
            "output_dir": output_dir,
            "media_dir": base_path["media"],
            "excel_dir": base_path["excel"],
            "works": result or []
        }, time.time() - t0)
    except ValueError as e:
        if 'cid' in dir() and cid:
            progress_registry.update(cid, status="error", message="采集失败")
        raise safe_client_error(e, public_message="采集失败", context="fetch-user")
    except Exception as e:
        if 'cid' in dir() and cid:
            progress_registry.update(cid, status="error", message="采集失败")
        raise safe_http_error(e, context="fetch-user")


@router.post("/data/fetch-search")
async def api_fetch_search(req: SearchWorksRequest, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from main import Data_Spider
        auth, base_path = util_init()
        output_dir = resolve_output_dir(req.output_dir, "Downloads/search")
        base_path = {"media": os.path.join(output_dir, "media_datas"),
                     "excel": os.path.join(output_dir, "excel_datas")}
        for p in base_path.values():
            os.makedirs(p, exist_ok=True)

        spider = Data_Spider()
        save_choice = build_save_choice(req.save_media, req.save_excel)

        cid = progress_registry.progress_id("search")
        progress_registry.register(cid, "search", req.query, total_items=req.require_num)

        result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: progress_registry.run_with_progress(
                cid,
                lambda: spider.spider_some_search_work(
                    auth, req.query, req.require_num, base_path,
                    save_choice, sort_type=req.sort_type,
                    publish_time=req.publish_time,
                    filter_duration=req.filter_duration,
                    search_range=req.search_range,
                    content_type=req.content_type,
                    export_unified=req.save_unified,
                    video_quality=req.video_quality,
                    should_cancel=lambda: progress_registry.cancel_requested(cid),
                ),
            )
        )
        count = len(result or [])
        cancelled = progress_registry.cancel_requested(cid)
        progress_registry.update(cid, status="cancelled" if cancelled else "completed", progress=100,
                        message=(f"已取消，已完成 {count} 个作品" if cancelled else f"完成，共 {count} 个作品"),
                        items_found=count, items_downloaded=count,
                        total_items=count)
        return format_summary({
            "status": "cancelled" if cancelled else "completed",
            "output_dir": output_dir,
            "media_dir": base_path["media"],
            "excel_dir": base_path["excel"],
            "works": result or []
        }, time.time() - t0)
    except ValueError as e:
        if 'cid' in dir() and cid:
            progress_registry.update(cid, status="error", message="搜索失败")
        raise safe_client_error(e, public_message="搜索失败", context="fetch-search")
    except Exception as e:
        if 'cid' in dir() and cid:
            progress_registry.update(cid, status="error", message="搜索失败")
        raise safe_http_error(e, context="fetch-search")


# ——————————————————————————————————————————
# Deep collection (fetch-deep)
# ——————————————————————————————————————————

# 深度采集并发配额：路由层 acquire、后台任务结束（无论成败）后经
# done callback 归还，防止 create_task 无界堆积后台任务（P1）。
_DEEP_COLLECT_MAX_CONCURRENT = 3
_deep_collect_semaphore = asyncio.Semaphore(_DEEP_COLLECT_MAX_CONCURRENT)


def _log_deep_operation(targets, stats, *, started_at: float, status: str, error_message: str = "") -> None:
    """深度采集结束后写入操作日志（与 single/user/search 口径一致）。

    stats 为 run_deep_collection 的返回统计（失败时为 None）；操作日志属
    审计旁路，写入失败不影响采集结果。
    """
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        target_value = (targets[0] if targets else "深度采集")[:500]
        extra = {"stats": stats} if stats else None
        op_id = db.create_operation("deep", "user", target_value, extra=extra)
        for t in targets:
            db.log_detail(op_id, "user", str(t)[:200])
        total = 0
        if stats:
            total = sum(
                int(stats.get(key) or 0)
                for key in ("profiles", "videos", "comments", "replies")
            )
        db.finish_operation(
            op_id,
            status,
            total_fetched=total,
            total_new=0,
            duration_ms=int((time.time() - started_at) * 1000),
            error_message=error_message or None,
        )
    except Exception:
        pass


async def _run_deep_collection_task(cid: str, req: DeepCollectRequest) -> None:
    """后台执行深度采集：用户信息 / 作品列表 / 评论 / 回复 单链路。

    异步任务（create_task 启动），进度写 COLLECTION_PROGRESS，取消通过
    注册表条目的 cancel_requested 标志由编排器循环检查。
    """
    started_at = time.time()
    # targets 规范化在 try 外初始化：except 路径（_log_deep_operation）会
    # 引用它，若在 try 内才赋值，提前抛错会触发 UnboundLocalError（P2）
    targets = [t.strip() for t in req.targets if t and t.strip()]
    try:
        from services.collect.orchestrator import DeepCollectOptions, run_deep_collection
        auth, _ = util_init()
        cookie = getattr(auth, "cookie_str", "") or ""
        output_dir = resolve_output_dir(req.output_dir, "Downloads/deep")
        options = DeepCollectOptions(
            crawl_profile=req.crawl_profile,
            crawl_posts=req.crawl_posts,
            crawl_comments=req.crawl_comments,
            crawl_replies=req.crawl_replies,
            save_media=req.save_media,
            video_quality=req.video_quality,
            output_dir=output_dir,
            posts_limit=req.posts_limit,
            page_size=req.page_size,
            request_delay=req.request_delay,
            comment_page_size=req.comment_page_size,
            reply_concurrency=req.reply_concurrency,
        )

        def _progress(message: str) -> None:
            progress_registry.update(cid, message=message)

        def _should_cancel() -> bool:
            return progress_registry.cancel_requested(cid)

        progress_registry.update(cid, total_items=len(targets))
        stats = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: progress_registry.run_with_progress(
                cid,
                lambda: asyncio.run(run_deep_collection(
                    cookie, targets, options,
                    on_progress=_progress,
                    should_cancel=_should_cancel,
                )),
            ),
        )
        summary = (
            f"深度采集完成：{stats.get('targets', 0)} 个用户"
            f"（用户信息 {stats.get('profiles', 0)} · 作品 {stats.get('videos', 0)}"
            f" · 评论 {stats.get('comments', 0)} · 回复 {stats.get('replies', 0)}"
            f" · 失败 {stats.get('failed', 0)}）"
        )
        deep_failed = int(stats.get("failed", 0) or 0)
        has_results = any(stats.get(key, 0) for key in ("profiles", "videos", "comments", "replies"))
        final_status = ("partial_failed" if has_results else "error") if deep_failed else "completed"
        progress_registry.update(cid, status=final_status, progress=100, message=summary)
        _log_deep_operation(targets, stats, started_at=started_at, status="failed" if deep_failed else "success")
    except Exception as exc:
        msg = str(exc)[:200]
        if "任务已被用户停止" in msg:
            progress_registry.update(cid, status="cancelled", message="任务已取消")
        else:
            progress_registry.update(cid, status="error", message=f"深度采集失败：{msg}")
        _log_deep_operation(targets, None, started_at=started_at,
                            status="cancelled" if "任务已被用户停止" in msg else "failed", error_message=msg)


@router.post("/data/fetch-deep")
async def api_fetch_deep(req: DeepCollectRequest, _auth: bool = Depends(require_auth)):
    """创建深度采集任务：立即返回任务 cid，实际采集在后台执行。"""
    targets = [t.strip() for t in req.targets if t and t.strip()]
    if not targets:
        raise safe_client_error(ValueError("目标链接不能为空"), public_message="请至少填写一个用户主页链接", context="fetch-deep")
    if not (req.crawl_profile or req.crawl_posts or req.crawl_comments or req.crawl_replies):
        raise safe_client_error(ValueError("未选择采集项"), public_message="请至少勾选一项采集内容", context="fetch-deep")
    if _deep_collect_semaphore.locked():
        # 并发配额已满：明确 429，拒绝创建新任务（配额在任务结束后归还）
        raise HTTPException(
            status_code=429,
            detail=f"深度采集任务已达并发上限（{_DEEP_COLLECT_MAX_CONCURRENT} 个），请等待现有任务完成后再试",
        )

    cid = progress_registry.progress_id("deep")
    progress_registry.register(cid, "deep", targets[0], total_items=len(targets))
    progress_registry.update(cid, message=f"深度采集任务已创建：{len(targets)} 个目标")
    await _deep_collect_semaphore.acquire()
    try:
        task = asyncio.create_task(_run_deep_collection_task(cid, req))
    except Exception:
        _deep_collect_semaphore.release()
        raise
    # 任务结束（无论成败）归还配额；用 done callback 而非任务体内 finally，
    # 避免测试替身/直接调用任务协程时对未持有的配额误释放
    task.add_done_callback(lambda _t: _deep_collect_semaphore.release())
    return format_summary({
        "status": "created",
        "cid": cid,
        "target_count": len(targets),
        "output_dir": resolve_output_dir(req.output_dir, "Downloads/deep"),
    }, 0)


@router.get("/data/export-comment-thread")
async def api_export_comment_thread(
    aweme_id: str = Query(..., min_length=1, max_length=64),
    limit: int = Query(0, ge=0, le=100000),
    _auth: bool = Depends(require_auth),
):
    """导出单作品的评论+回复为树形 CSV（评论 → 回复 → 回复的回复）。

    limit 用于控制评论数量上限（0=全部），防止超大作品导出文件过大。
    """
    if not str(aweme_id).strip().isdigit():
        raise safe_client_error(ValueError("aweme_id 必须为数字"), public_message="作品ID格式不正确", context="export-comment-thread")

    from services.collect.database import get_database
    from services.collect.thread_export import THREAD_COLUMNS, build_thread_rows, thread_rows_to_csv

    db = get_database()
    placeholder = db._get_placeholder()
    comments = db.query(
        f"SELECT aweme_id, cid, text, digg_count, create_time, user_nickname, reply_comment_total "
        f"FROM comments WHERE aweme_id = {placeholder} ORDER BY create_time ASC",
        (aweme_id,),
    ) or []
    if limit > 0:
        comments = comments[:limit]
    replies = db.query(
        f"SELECT aweme_id, cid, comment_id, reply_id, reply_to_reply_id, text, digg_count, create_time, "
        f"user_nickname, reply_to_username FROM replies WHERE aweme_id = {placeholder}",
        (aweme_id,),
    ) or []
    # 回复与评论共用同一 limit 上限（0=全部）：原实现只裁 comments、replies
    # 全量载入内存，超大作品下内存无界（P2）。取舍：评论被截断后其回复同样
    # 截断，导出保证"前 limit 条评论及其可见回复"的树形完整性
    if limit > 0:
        replies = replies[:limit]

    if not comments and not replies:
        raise safe_client_error(ValueError("无数据"), public_message="该作品暂无评论数据", context="export-comment-thread", status_code=404)

    rows = build_thread_rows(comments, replies)
    csv_text = thread_rows_to_csv(rows, THREAD_COLUMNS)
    filename = f"评论树_{aweme_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    headers = {
        "Content-Disposition": _content_disposition(filename),
    }
    return StreamingResponse(
        iter([csv_text.encode("utf-8-sig")]),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


# ——————————————————————————————————————————
# Collection Progress API
# ——————————————————————————————————————————

@router.get("/progress/collections")
async def api_progress_collections(_auth: bool = Depends(require_auth)):
    return format_summary(progress_registry.snapshot(), 0)


@router.delete("/progress/collections/{cid}")
async def api_progress_delete(cid: str, _auth: bool = Depends(require_auth)):
    if not progress_registry.remove(cid):
        raise HTTPException(status_code=409, detail="任务正在运行，请先取消后再移除")
    return {"success": True}


@router.post("/progress/collections/{cid}/cancel")
async def api_progress_cancel(cid: str, _auth: bool = Depends(require_auth)):
    """请求取消运行中的采集任务（置标志，由采集循环检查后停止）。"""
    ok, message = progress_registry.request_cancel(cid)
    return format_summary({"success": ok, "message": message}, 0)

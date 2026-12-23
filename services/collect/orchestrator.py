
"""深度采集编排器：把用户主页链接串成 用户信息→作品列表→评论→回复 单链路执行。

独立模块（批量采集已移除，本模块不受影响）：
- 存储沿用 services/collect 的 StorageManager（CSV + SQLite 双写，同一张 douyin.db）
- 评论/回复的数据源为本次任务写入数据库的该用户作品（与批量采集行为一致，
  去重由存储层保证；勾选评论/回复会自动补采前置的作品列表）
- 取消通过 should_cancel 回调检查（由 Web 层提供）
"""

from __future__ import annotations

from bootstrap import ensure_src_path

ensure_src_path()

from dataclasses import dataclass
from typing import Any, Callable, Optional

from services.collect.api import CollectApiError
from services.collect.bridge import CurrentBridge
from services.collect.field_config import CollectConfig
from services.collect.logger import logger
from services.collect.services.comment_service import CommentService
from services.collect.services.profile_service import ProfileService
from services.collect.services.reply_service import ReplyService
from services.collect.services.storage import StorageManager
from services.collect.services.video_service import VideoService
from services.collect.errors import TaskCancelledError

ProgressCallback = Callable[[str], None]
CancelCallback = Callable[[], bool]

# 评论/回复采集时的单次循环休眠上限（防接口风控）
_COMMENT_DELAY_CAP = 0.8
_REPLY_DELAY_CAP = 0.3


@dataclass
class DeepCollectOptions:
    """深度采集任务选项（由 Web 层解析请求参数后传入）。"""

    crawl_profile: bool = True
    crawl_posts: bool = True
    crawl_comments: bool = False
    crawl_replies: bool = False
    save_media: bool = False
    video_quality: str = "auto"
    output_dir: Optional[str] = None
    posts_limit: int = 0
    page_size: int = 30
    request_delay: float = 1.0
    comment_page_size: int = 50
    reply_concurrency: int = 3


def _check_cancel(should_cancel: Optional[CancelCallback]) -> None:
    if should_cancel and should_cancel():
        raise TaskCancelledError("任务已被用户停止")


def _progress(on_progress: Optional[ProgressCallback], message: str) -> None:
    logger.info(message)
    if on_progress:
        on_progress(message)


async def _collect_one_user(
    cookie: str,
    sec_uid: str,
    source_target: str,
    options: DeepCollectOptions,
    on_progress: Optional[ProgressCallback],
    should_cancel: Optional[CancelCallback],
) -> dict[str, int]:
    """采集单个用户的四类数据，返回 {profiles, videos, comments, replies} 统计。"""
    config = CollectConfig()
    result = {"profiles": 0, "videos": 0, "comments": 0, "replies": 0, "failed": 0}

    need_posts = options.crawl_posts or options.crawl_comments or options.crawl_replies
    need_comments = options.crawl_comments or options.crawl_replies

    # 1) 用户信息（勾选时）：先取一次资料拿昵称，用于 CSV 目录名
    if options.crawl_profile:
        _check_cancel(should_cancel)
        _progress(on_progress, f"[{sec_uid[:12]}...] 采集用户信息")
        service = ProfileService(sec_uid, cookie)
        try:
            raw = await service.fetch(source_target=source_target)
            if raw and raw[0].get("nickname"):
                config.set_runtime_user_display_name(sec_uid, str(raw[0]["nickname"]))
            stats = await service.run(source_target=source_target)
            result["profiles"] = max(int(stats.get("new", 0)), int(stats.get("total", 0)))
            result["failed"] += int(stats.get("failed", 0) or 0)
        finally:
            await service.close()

    # 2) 作品列表（勾选时，或评论/回复需要时自动补采）
    video_ids: list[str] = []
    if need_posts:
        _check_cancel(should_cancel)
        _progress(on_progress, f"[{sec_uid[:12]}...] 采集作品列表")
        service = VideoService(sec_uid, cookie)
        try:
            stats = await service.run(
                page_size=options.page_size,
                delay=options.request_delay,
                limit=options.posts_limit,
                source_target=source_target,
                output_tag="deep",
                video_quality=options.video_quality,
                skip_downloaded_media=False,
                should_cancel=should_cancel,
            )
            result["videos"] = max(int(stats.get("new", 0)), int(stats.get("total", 0)))
            result["failed"] += int(stats.get("failed", 0) or 0)
        finally:
            await service.close()

    # 3) 评论（勾选时，或回复需要时自动补采）：源 = 该用户已入库的作品
    if need_comments:
        video_ids = _video_ids_for(sec_uid)
        if not video_ids:
            _progress(on_progress, f"[{sec_uid[:12]}...] 没有可采集评论的作品，跳过")
        else:
            _check_cancel(should_cancel)
            _progress(on_progress, f"[{sec_uid[:12]}...] 采集评论（{len(video_ids)} 个作品）")
            service = CommentService(sec_uid, cookie)
            try:
                stats = await service.run(
                    source="db",
                    aweme_ids=video_ids,
                    page_size=options.comment_page_size,
                    delay=min(options.request_delay, _COMMENT_DELAY_CAP),
                    source_target=source_target,
                    output_tag="deep",
                    should_cancel=should_cancel,
                )
                result["comments"] = max(int(stats.get("new", 0)), int(stats.get("total", 0)))
                result["failed"] += int(stats.get("failed", 0) or 0)
            finally:
                await service.close()

    # 4) 回复（勾选时）：源 = 该用户评论中 reply_comment_total>0 的评论
    if options.crawl_replies:
        if not video_ids:
            video_ids = _video_ids_for(sec_uid)
        _check_cancel(should_cancel)
        _progress(on_progress, f"[{sec_uid[:12]}...] 采集回复")
        service = ReplyService(sec_uid, cookie)
        try:
            stats = await service.run(
                source="db",
                aweme_ids=video_ids or None,
                page_size=50,
                delay=min(options.request_delay, _REPLY_DELAY_CAP),
                concurrency=options.reply_concurrency,
                should_cancel=should_cancel,
            )
            result["replies"] = max(int(stats.get("new", 0)), int(stats.get("total", 0)))
            result["failed"] += int(stats.get("failed", 0) or 0)
        finally:
            await service.close()

    return result


def _video_ids_for(sec_uid: str) -> list[str]:
    """返回该用户已入库的作品 ID（评论/回复的数据源）。"""
    try:
        storage = StorageManager(
            sec_uid=sec_uid,
            data_type="video",
            table_name="videos",
            id_field="aweme_id",
            csv_filename="videos.csv",
        )
        return storage.get_video_ids("db")
    except Exception as exc:
        logger.warning(f"读取作品列表失败 {sec_uid}: {exc}")
        return []


async def _collect_one_work(
    cookie: str,
    resolved: dict,
    options: DeepCollectOptions,
    on_progress: Optional[ProgressCallback],
    should_cancel: Optional[CancelCallback],
) -> dict[str, int]:
    """采集单个作品的评论/回复（作品链接目标）。

    resolved 来自 CurrentBridge.resolve_target：含作者 sec_uid、nickname、
    aweme_id、video_timestamp（发布时间）。评论/回复按作者归属存储。
    """
    config = CollectConfig()
    sec_uid = str(resolved.get("sec_uid") or "")
    aweme_id = str(resolved.get("aweme_id") or "")
    if not sec_uid or not aweme_id:
        raise ValueError("作品链接缺少作者或作品信息")
    nickname = str(resolved.get("nickname") or "")
    if nickname:
        config.set_runtime_user_display_name(sec_uid, nickname)
    video_ts = int(resolved.get("video_timestamp") or 0) or None
    work_label = f"作品 {aweme_id[:12]}..."
    result = {"profiles": 0, "videos": 0, "comments": 0, "replies": 0, "failed": 0}

    # 用户信息/作品列表对单作品无意义：忽略并提示，不中断任务
    if options.crawl_profile or options.crawl_posts:
        _progress(on_progress, f"[{work_label}] 作品链接仅支持评论/回复，已忽略用户信息/作品列表")

    if options.crawl_comments or options.crawl_replies:
        _check_cancel(should_cancel)
        _progress(on_progress, f"[{work_label}] 采集评论")
        service = CommentService(sec_uid, cookie)
        try:
            stats = await service.run(
                source="db",
                aweme_ids=[aweme_id],
                page_size=options.comment_page_size,
                delay=min(options.request_delay, _COMMENT_DELAY_CAP),
                source_target=str(resolved.get("source_target") or ""),
                output_tag="deep",
                video_timestamps_override={aweme_id: video_ts} if video_ts else {},
                should_cancel=should_cancel,
            )
            result["comments"] = max(int(stats.get("new", 0)), int(stats.get("total", 0)))
            result["failed"] += int(stats.get("failed", 0) or 0)
        finally:
            await service.close()

    if options.crawl_replies:
        _check_cancel(should_cancel)
        _progress(on_progress, f"[{work_label}] 采集回复")
        service = ReplyService(sec_uid, cookie)
        try:
            stats = await service.run(
                source="db",
                aweme_ids=[aweme_id],
                page_size=50,
                delay=min(options.request_delay, _REPLY_DELAY_CAP),
                concurrency=options.reply_concurrency,
                should_cancel=should_cancel,
            )
            result["replies"] = max(int(stats.get("new", 0)), int(stats.get("total", 0)))
            result["failed"] += int(stats.get("failed", 0) or 0)
        finally:
            await service.close()

    return result


async def run_deep_collection(
    cookie: str,
    targets: list[str],
    options: DeepCollectOptions,
    *,
    on_progress: Optional[ProgressCallback] = None,
    should_cancel: Optional[CancelCallback] = None,
) -> dict[str, Any]:
    """执行深度采集链路，返回聚合统计 {targets, profiles, videos, comments, replies, failed}。

    单个目标失败不影响其余目标；取消（TaskCancelledError）向上抛出。
    """
    config = CollectConfig()
    config.set_storage_mode("both")
    config.set_download_media(bool(options.save_media))
    if options.output_dir:
        config.set_runtime_csv_root(options.output_dir)
        config.set_runtime_media_root(f"{options.output_dir}/media_datas")

    stats = {"targets": 0, "profiles": 0, "videos": 0, "comments": 0, "replies": 0, "failed": 0}
    if not targets:
        return stats

    for raw_target in targets:
        _check_cancel(should_cancel)
        try:
            target = CurrentBridge.normalize_target(str(raw_target).strip())
        except ValueError as exc:
            stats["failed"] += 1
            _progress(on_progress, f"目标无效，跳过：{raw_target}（{exc}）")
            continue
        target_type = target.get("target_type")
        if target_type == "user" and target.get("sec_uid"):
            sec_uid = str(target["sec_uid"])
            source_target = str(target.get("source_target") or raw_target)
            try:
                per = await _collect_one_user(cookie, sec_uid, source_target, options, on_progress, should_cancel)
            except TaskCancelledError:
                raise
            except CollectApiError as exc:
                # 接口业务错误（Cookie 失效 / 风控）：单独给出可读提示，便于用户判断是否需要换 Cookie
                stats["failed"] += 1
                _progress(on_progress, f"[{sec_uid[:12]}...] 接口返回错误，已跳过该用户：{exc}")
                continue
            except Exception as exc:
                stats["failed"] += 1
                _progress(on_progress, f"[{sec_uid[:12]}...] 采集失败：{exc}")
                continue
        elif target_type == "work" and target.get("aweme_id"):
            work_id = str(target["aweme_id"])
            try:
                # 作品链接需反查作者 sec_uid 与发布时间，用于评论/回复的归属与存储
                resolved = await CurrentBridge.resolve_target(str(raw_target).strip(), cookie)
                per = await _collect_one_work(cookie, resolved, options, on_progress, should_cancel)
            except TaskCancelledError:
                raise
            except CollectApiError as exc:
                stats["failed"] += 1
                _progress(on_progress, f"[作品 {work_id[:12]}...] 接口返回错误，已跳过该作品：{exc}")
                continue
            except Exception as exc:
                stats["failed"] += 1
                _progress(on_progress, f"[作品 {work_id[:12]}...] 采集失败：{exc}")
                continue
        else:
            stats["failed"] += 1
            _progress(on_progress, f"无法识别的目标，跳过：{raw_target}")
            continue
        stats["targets"] += 1
        stats["failed"] += int(per.get("failed", 0) or 0)
        for key in ("profiles", "videos", "comments", "replies"):
            stats[key] += per.get(key, 0)

    return stats

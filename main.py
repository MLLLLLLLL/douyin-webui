# coding=utf-8

from bootstrap import ensure_src_path

ensure_src_path()

import argparse

import concurrent.futures

import json

import os

import re

import threading

import time

from typing import Any

from loguru import logger

from utils.runtime_io import configure_utf8_stdio

from services.collect.bridge import CurrentBridge

from services.collect.api import CollectApiError, DouyinAPI

from services.collect.export_adapter import export_current_work_infos, export_profile_from_current_user

from services.collect.helpers import build_save_choice

from services.collect.runtime import init

from utils.data_util import handle_work_info, download_work, save_to_xlsx

from utils.filename_safety import safe_component

from utils.progress import emit_progress

from utils.app_paths import get_runtime_root

from utils.collect_session import CollectSession, CollectSessionConfig, build_session_id, open_session

configure_utf8_stdio()

WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")

WORK_ID_RE = re.compile(r"/(?:video|note)/(\d+)")


def safe_output_filename(value: str, fallback: str = "output", max_length: int = 80) -> str:
    """Build a filename stem from display text without allowing path syntax."""
    return safe_component(value, fallback=fallback, max_length=max_length)

# 全局共享的异步桥接线程池：web_server 每个请求都会新建 Data_Spider，
# 若在线程池挂在实例上永不 shutdown，会导致线程持续累积泄漏。
_SHARED_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="async_bridge"
)


def shutdown_shared_executor(wait: bool = True) -> None:
    """关闭全局共享的异步桥接线程池（服务退出时调用，幂等）。

    供 web_server 进程退出路径调用；重复调用/未调用都不会影响后续
    _run_async 的使用（shutdown 后重新 submit 会抛异常，调用方需保证
    在不再有异步任务时关闭）。
    """
    _SHARED_EXECUTOR.shutdown(wait=wait)


def _safe_excel_path(excel_base: str, excel_name: str) -> str:
    """构造单作品 Excel 输出路径（第二道防线）。

    excel_name 在 web_server 层已由调用方净化，这里在拼接前再次校验：
    拒绝含路径分隔符（\\ /）或 .. 的输入，并用 safe_output_filename
    净化文件名后再拼接到 excel_base 下，防止路径穿越写出 datas/。
    """
    raw = str(excel_name or "")
    if any(sep in raw for sep in ("\\", "/")) or ".." in raw:
        raise ValueError(f"非法的 Excel 文件名: {raw!r}")
    stem = safe_output_filename(raw, fallback="output")
    return os.path.abspath(os.path.join(excel_base, f"{stem}.xlsx"))

def resolve_output_dir(output_dir: str, *, sandbox: bool | None = None) -> str:

    if not output_dir:

        raise ValueError("output_dir 不能为空")

    if os.name != "nt" and WINDOWS_DRIVE_PATH_RE.match(output_dir):

        raise ValueError(

            f"当前系统不支持 Windows 盘符路径: {output_dir}. "

            "请改用当前系统的绝对路径。"

        )

    use_sandbox = sandbox
    if use_sandbox is None:
        use_sandbox = os.getenv("DOUYIN_GET_CLI_SANDBOX_OUTPUT", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
    if use_sandbox:
        from utils.output_dir import resolve_output_dir as secure_resolve
        try:
            return secure_resolve(output_dir, "")
        except Exception as exc:
            detail = getattr(exc, "detail", None) or str(exc)
            raise ValueError(str(detail)) from exc

    return os.path.abspath(output_dir)

def override_output_paths(base_path: dict, output_dir: str, *, sandbox: bool | None = None) -> dict:

    if not output_dir:

        return dict(base_path)

    root = resolve_output_dir(output_dir, sandbox=sandbox)

    media_base_path = os.path.join(root, "media_datas")

    excel_base_path = os.path.join(root, "excel_datas")

    os.makedirs(media_base_path, exist_ok=True)

    os.makedirs(excel_base_path, exist_ok=True)

    updated = dict(base_path)

    updated["media"] = media_base_path

    updated["excel"] = excel_base_path

    return updated

def extract_work_id(value: str) -> str:

    match = WORK_ID_RE.search(value or "")

    if match:

        return match.group(1)

    stripped = (value or "").strip()

    return stripped if stripped.isdigit() else ""

def emit_session_progress(session: CollectSession, stage: str, **payload) -> None:

    emit_progress(

        "session",

        stage=stage,

        session_id=session.session_id,

        completed=session.completed_count,

        total=session.total,

        status=session.status,

        **payload,

    )

def emit_task_progress(session: CollectSession, task_kind: str, stage: str = "progress") -> None:

    emit_progress(

        "task",

        stage=stage,

        total=session.total,

        current=session.completed_count,

        task_kind=task_kind,

    )

def save_session_excel(session: CollectSession | None, base_path: dict, excel_name: str) -> None:

    if session is None or not excel_name:

        return

    rows = session.load_results()

    if not rows:

        return

    file_path = _safe_excel_path(base_path["excel"], excel_name)

    save_to_xlsx(rows, file_path)

def pause_if_requested(

    session: CollectSession | None,

    base_path: dict,

    save_choice: str,

    excel_name: str,

) -> bool:

    if session is None or not session.is_pause_requested():

        return False

    if save_choice in {"all", "excel"}:

        save_session_excel(session, base_path, excel_name)

    session.mark_paused()

    emit_session_progress(session, "paused")

    return True

def emit_manual_item_progress(work_info: dict[str, Any], stage: str) -> None:

    emit_progress(

        "item",

        stage=stage,

        item_id=work_info.get("work_id", ""),

        title=work_info.get("title", ""),

        work_type=work_info.get("work_type", ""),

    )

# 线程局部存储，跟踪当前操作
_thread_local = threading.local()


def _ensure_operation(mode: str = "manual", target_type: str = "work",
                      target_value: str = "") -> str:
    """获取或创建当前线程的操作日志记录"""
    if not hasattr(_thread_local, 'current_op_id') or _thread_local.current_op_id is None:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        op_id = db.create_operation(mode, target_type, target_value)
        _thread_local.current_op_id = op_id
        _thread_local.op_start_time = time.time()
        _thread_local.op_fetched = 0
        _thread_local.op_new = 0
    return _thread_local.current_op_id


def _log_work_completed(work_info: dict, task_kind: str) -> None:
    """记录一条作品数据到操作日志"""
    from services.history_db import HistoryDatabase
    db = HistoryDatabase()
    work_id = str(work_info.get("work_id") or "")
    if not work_id:
        return

    op_id = _ensure_operation(mode=task_kind or "manual", target_type="work",
                              target_value=str(work_info.get("work_url") or work_id))
    _thread_local.op_fetched = getattr(_thread_local, 'op_fetched', 0) + 1

    db.log_detail(op_id, "work", work_id)
    # 尝试用整数和字符串两种形式
    try:
        db.update_provenance("videos", "aweme_id", int(work_id), op_id)
    except ValueError:
        db.update_provenance("videos", "aweme_id", work_id, op_id)


def _finish_operation(status: str = "success", error_message: str = None) -> None:
    """完成当前线程的操作日志"""
    from services.history_db import HistoryDatabase
    op_id = getattr(_thread_local, 'current_op_id', None)
    if op_id:
        db = HistoryDatabase()
        elapsed = int((time.time() - getattr(_thread_local, 'op_start_time', time.time())) * 1000)
        total_new = db.query_one(
            "SELECT COUNT(*) as cnt FROM operation_log_details WHERE operation_id=? AND action='discovered'",
            (op_id,)
        ) or {}
        db.finish_operation(op_id, status,
                            total_fetched=getattr(_thread_local, 'op_fetched', 0),
                            total_new=(total_new.get('cnt') or 0),
                            duration_ms=elapsed,
                            error_message=error_message)
        _thread_local.current_op_id = None


import functools


def _op_logging(method):
    """Decorator: wrap spider method with operation logging."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        _thread_local.current_op_id = None
        try:
            result = method(self, *args, **kwargs)
            should_cancel = kwargs.get("should_cancel")
            _finish_operation("cancelled" if should_cancel and should_cancel() else "success")
            return result
        except Exception as e:
            _finish_operation("failed", str(e))
            raise
    return wrapper


def complete_work(

    work_info: dict[str, Any],

    base_path: dict,

    save_choice: str,

    export_unified: bool,

    video_quality: str,

    session: CollectSession | None,

    task_kind: str,

) -> None:

    emitted_by_download = save_choice == "all" or "media" in save_choice

    if emitted_by_download:

        download_work(work_info, base_path["media"], save_choice, video_quality=video_quality)

    elif session is not None:

        emit_manual_item_progress(work_info, "start")

    if export_unified and session is not None:

        export_current_work_infos([work_info], output_dir=os.path.dirname(base_path['media']))

    if session is not None:

        session.mark_completed(str(work_info.get("work_id") or ""), work_info)

        emit_task_progress(session, task_kind)

    # ——— 操作日志钩子 ———
    try:
        _log_work_completed(work_info, task_kind)
    except Exception:
        pass


def mark_work_failed(
    session: CollectSession | None,
    work_id: str,
    exc: Exception,
    task_kind: str,
) -> None:
    """单条作品处理失败：记日志、写入会话 failed_ids、发失败进度事件；不中断整批。

    CollectSession.mark_failed 只接受 item_id，失败原因记录到日志与进度事件。
    """
    reason = f"{type(exc).__name__}: {exc}"
    logger.error(f"作品 {work_id or '<unknown>'} 处理失败，已跳过: {reason}")
    if session is not None:
        session.mark_failed(work_id)
    emit_progress(
        "item",
        stage="failed",
        item_id=work_id,
        task_kind=task_kind,
        error=reason[:200],
    )


def session_start(

    session: CollectSession | None,

    total: int,

    task_kind: str,

) -> None:

    if session is None:

        emit_progress("task", stage="start", total=total, task_kind=task_kind)

        return

    session.set_total(total)

    emit_session_progress(session, "start")

    emit_progress("task", stage="start", total=total, current=session.completed_count, task_kind=task_kind)

class Data_Spider():

    def __init__(self):

        self._cookie_str = ""

    def _run_async(self, coro):

        import asyncio

        try:

            loop = asyncio.get_running_loop()

        except RuntimeError:

            # 当前线程没有运行中的事件循环（如 CLI 子线程），新起循环运行

            return asyncio.run(coro)

        if loop.is_running():

            # 事件循环已在运行（如 FastAPI 环境），提交到全局共享线程池执行，

            # 避免每实例新建线程池导致线程累积泄漏

            fut = _SHARED_EXECUTOR.submit(asyncio.run, coro)

            return fut.result()

        return loop.run_until_complete(coro)

    def spider_work(self, auth, work_url: str, proxies=None):
        """
        爬取一个作品的信息
        :param auth : 用户认证信息
        :param work_url: 作品链接
        :return:
        """
        work_info = self._run_async(CurrentBridge.fetch_work_info(work_url, auth.cookie_str))

        logger.info(f'爬取作品信息 {work_url}')

        return work_info

    @_op_logging
    def spider_some_work(self, auth, works: list, base_path: dict, save_choice: str, excel_name: str = '', proxies=None, export_unified: bool = True, video_quality: str = "auto", session: CollectSession | None = None, should_cancel=None):

        """
        爬取一些作品的信息
        :param auth: 用户认证信息
        :param works: 作品链接列表
        :param base_path: 保存路径
        :param save_choice: 保存方式 all: 保存所有的信息, media: 保存视频和图片（media-video只下载视频, media-image只下载图片，media都下载）, excel: 保存到excel
        :param excel_name: excel文件名
        :return:
        """

        if (save_choice == 'all' or save_choice == 'excel') and excel_name == '':

            raise ValueError('excel_name 不能为空')

        work_list = []

        session_start(session, len(works), "single")

        for work_url in works:

            if should_cancel and should_cancel():
                break

            if session is not None and extract_work_id(work_url) in session.completed_ids:

                emit_progress("item", stage="skipped", item_id=extract_work_id(work_url))

                continue

            if pause_if_requested(session, base_path, save_choice, excel_name):

                return

            work_info = self.spider_work(auth, work_url)

            work_list.append(work_info)

            complete_work(work_info, base_path, save_choice, export_unified, video_quality, session, "single")

            if should_cancel and should_cancel():
                break

            if pause_if_requested(session, base_path, save_choice, excel_name):

                return

        output_rows = session.load_results() if session is not None else work_list

        if save_choice == 'all' or save_choice == 'excel':

            if session is not None:

                save_session_excel(session, base_path, excel_name)

            else:

                file_path = _safe_excel_path(base_path['excel'], excel_name)

                save_to_xlsx(output_rows, file_path)

        if export_unified and session is None:

            export_current_work_infos(work_list, output_dir=os.path.dirname(base_path['media']))

        cancelled = bool(should_cancel and should_cancel())
        if session is not None:
            session.mark_paused() if cancelled else session.mark_finished()

        emit_progress("task", stage="cancelled" if cancelled else "done", total=len(works), current=len(output_rows), task_kind="single")

        return output_rows

    @_op_logging
    def spider_user_all_work(self, auth, user_url: str, base_path: dict, save_choice: str, excel_name: str = '', proxies=None, export_unified: bool = True, video_quality: str = "auto", session: CollectSession | None = None, should_cancel=None):

        """
        爬取一个用户的所有作品
        :param auth: 用户认证信息
        :param user_url: 用户链接
        :param base_path: 保存路径
        :param save_choice: 保存方式 all: 保存所有的信息, media: 保存视频和图片（media-video只下载视频, media-image只下载图片，media都下载）, excel: 保存到excel
        :param excel_name: excel文件名
        :param proxies: 代理
        :return:
        """

        user_id = user_url.split("/")[-1].split("?")[0]

        async def _fetch_user_info():

            async with DouyinAPI(auth.cookie_str) as api:

                return await api.fetch_user_profile(user_id)

        async def _fetch_all_works():

            async with DouyinAPI(auth.cookie_str) as api:

                cancel_options = {"should_cancel": should_cancel} if should_cancel else {}
                return await api.fetch_user_all_works(user_id, **cancel_options)

        try:
            user_info = self._run_async(_fetch_user_info())
            if not isinstance(user_info, dict) or user_info.get("error") or not user_info.get("user"):
                raise CollectApiError.from_response(
                    user_info, endpoint="user/profile/other", context=f"获取用户 {user_url} 资料失败",
                )
            work_list = self._run_async(_fetch_all_works())
        except CollectApiError as exc:
            # 接口错误（Cookie 失效 / 风控 / 网络）：给出可读原因后向上抛出，
            # 不再打印"作品数量: 0"并按成功返回
            logger.error(f"用户 {user_url} 采集中止：{exc}")
            raise
        work_info_list = []
        logger.info(f'用户 {user_url} 作品数量: {len(work_list)}')

        session_start(session, len(work_list), "user")

        if save_choice == 'all' or save_choice == 'excel':

            nickname = (user_info.get('user') or {}).get('nickname', '')
            stem = safe_output_filename(f"{nickname}_{user_id}", fallback=user_id or "user", max_length=60)
            excel_name = f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}"

        if export_unified:

            export_profile_from_current_user(user_info['user'], source_target=user_url, output_dir=os.path.dirname(base_path['media']))

        for work_info in work_list:
            if should_cancel and should_cancel():
                break
            work_id = str(work_info.get("aweme_id") or "")
            if session is not None and work_id in session.completed_ids:
                emit_progress("item", stage="skipped", item_id=work_id)
                continue
            if pause_if_requested(session, base_path, save_choice, excel_name):
                return
            try:
                work_info['author'].update(user_info['user'])
                work_info = handle_work_info(work_info)
                logger.info(f'爬取作品信息 {work_info["work_url"]}')
                complete_work(work_info, base_path, save_choice, export_unified, video_quality, session, "user")
            except Exception as exc:
                # 单条作品字段缺失（handle_work_info 硬索引 KeyError）或保存失败：
                # 记入会话 failed_ids 并继续，不丢弃整批（P1 单条隔离）
                mark_work_failed(session, work_id, exc, "user")
                continue
            work_info_list.append(work_info)
            if should_cancel and should_cancel():
                break
            if pause_if_requested(session, base_path, save_choice, excel_name):
                return

        output_rows = session.load_results() if session is not None else work_info_list

        if save_choice == 'all' or save_choice == 'excel':

            if session is not None:

                save_session_excel(session, base_path, excel_name)

            else:

                file_path = _safe_excel_path(base_path['excel'], excel_name)

                save_to_xlsx(output_rows, file_path)

        if export_unified and session is None:

            export_current_work_infos(work_info_list, output_dir=os.path.dirname(base_path['media']))

        cancelled = bool(should_cancel and should_cancel())
        if session is not None:
            session.mark_paused() if cancelled else session.mark_finished()

        emit_progress("task", stage="cancelled" if cancelled else "done", total=len(work_list), current=len(output_rows), task_kind="user")

        return output_rows

    @_op_logging
    def spider_some_search_work(self, auth, query: str, require_num: int, base_path: dict, save_choice: str,  sort_type: str, publish_time: str, filter_duration="", search_range="", content_type="",   excel_name: str = '', proxies=None, export_unified: bool = True, video_quality: str = "auto", session: CollectSession | None = None, should_cancel=None):

        """
            :param auth: DouyinAuth object.
            :param query: 搜索关键字.
            :param require_num: 搜索结果数量.
            :param base_path: 保存路径.
            :param save_choice: 保存方式 all: 保存所有的信息, media: 保存视频和图片（media-video只下载视频, media-image只下载图片，media都下载）, excel: 保存到excel
            :param sort_type: 排序方式 0 综合排序, 1 最多点赞, 2 最新发布.
            :param publish_time: 发布时间 0 不限, 1 一天内, 7 一周内, 180 半年内.
            :param filter_duration: 视频时长 空字符串 不限, 0-1 一分钟内, 1-5 1-5分钟内, 5-10000 5分钟以上
            :param search_range: 搜索范围 0 不限, 1 最近看过, 2 还未看过, 3 关注的人
            :param content_type: 内容形式 0 不限, 1 视频, 2 图文
            :param excel_name: excel文件名
        """

        work_info_list = []

        async def _fetch_search():

            async with DouyinAPI(auth.cookie_str) as api:

                cancel_options = {"should_cancel": should_cancel} if should_cancel else {}
                return await api.search_some_general_work(query, require_num, sort_type, publish_time, filter_duration, search_range, content_type, **cancel_options)

        try:
            work_list = self._run_async(_fetch_search())
        except CollectApiError as exc:
            logger.error(f"搜索「{query}」中止：{exc}")
            raise
        logger.info(f'搜索关键词 {query} 作品数量: {len(work_list)}')

        session_start(session, len(work_list), "search")

        if save_choice == 'all' or save_choice == 'excel':

            excel_name = f"{safe_output_filename(query, fallback='search', max_length=60)}_{time.strftime('%Y%m%d_%H%M%S')}"

        for work_info in work_list:
            if should_cancel and should_cancel():
                break

            raw_aweme = work_info.get("aweme_info", {})

            work_id = str(raw_aweme.get("aweme_id") or "")

            if session is not None and work_id in session.completed_ids:

                emit_progress("item", stage="skipped", item_id=work_id)

                continue

            if pause_if_requested(session, base_path, save_choice, excel_name):

                return

            # 日志只记录必要字段(作品 ID/标题截断/计数),不序列化完整 work_info
            # (其中含媒体签名 URL 等敏感信息,避免写入运行日志)
            _stats = raw_aweme.get("statistics") or {}

            logger.info(json.dumps({
                "aweme_id": work_id,
                "desc": (str(raw_aweme.get("desc") or ""))[:100],
                "aweme_type": raw_aweme.get("aweme_type"),
                "digg_count": _stats.get("digg_count"),
                "comment_count": _stats.get("comment_count"),
                "share_count": _stats.get("share_count"),
            }, ensure_ascii=False))

            try:
                logger.info(f'爬取作品信息 https://www.douyin.com/video/{work_id}')
                processed_work = handle_work_info(raw_aweme)
                complete_work(processed_work, base_path, save_choice, export_unified, video_quality, session, "search")
            except Exception as exc:
                # 单条搜索结果解析/保存失败：记入 failed_ids 并继续（P1 单条隔离）
                mark_work_failed(session, work_id, exc, "search")
                continue
            work_info_list.append(processed_work)
            if should_cancel and should_cancel():
                break
            if pause_if_requested(session, base_path, save_choice, excel_name):
                return

        output_rows = session.load_results() if session is not None else work_info_list

        if save_choice == 'all' or save_choice == 'excel':

            if session is not None:

                save_session_excel(session, base_path, excel_name)

            else:

                file_path = _safe_excel_path(base_path['excel'], excel_name)

                save_to_xlsx(output_rows, file_path)

        if export_unified and session is None:

            export_current_work_infos(work_info_list, output_dir=os.path.dirname(base_path['media']))

        cancelled = bool(should_cancel and should_cancel())
        if session is not None:
            session.mark_paused() if cancelled else session.mark_finished()

        emit_progress("task", stage="cancelled" if cancelled else "done", total=len(work_list), current=len(output_rows), task_kind="search")

        return output_rows
def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(description="douyin_get 数据抓取入口")

    parser.add_argument("--data-mode", choices=["single", "user", "search"], help="抓取模式")

    parser.add_argument("--work-url", help="单作品抓取链接")

    parser.add_argument("--user-url", help="用户主页链接")

    parser.add_argument("--query", help="搜索关键词")

    parser.add_argument("--save-media", action="store_true", help="下载媒体")

    parser.add_argument("--save-excel", action="store_true", help="导出 Excel")

    parser.add_argument("--save-unified", action="store_true", help="写入统一 SQLite/CSV")

    parser.add_argument("--output-dir", help="本次媒体和 Excel 输出目录")

    parser.add_argument("--collect-session", default="", help="采集会话 ID；auto 表示按参数自动生成")

    parser.add_argument("--resume-collect", action="store_true", help="继续已有采集会话，跳过已完成作品")

    parser.add_argument("--skip-collected-works", action="store_true", help="主页采集跳过同配置会话中已完成的作品")

    parser.add_argument(

        "--video-quality",

        choices=["auto", "highest", "1080p", "720p", "540p", "lowest"],

        default="auto",

        help="媒体下载的视频清晰度偏好",

    )

    parser.add_argument(

        "--sandbox-output",

        action="store_true",

        help="将 --output-dir 限制在 datas/ 子树内（与 Web 安全策略一致）",

    )

    return parser.parse_args()

def print_direct_run_help() -> None:

    print("请使用 app_entry.py 或传入 --data-mode 后运行 main.py。")

    print("")

    print("示例:")

    print("  python3 app_entry.py --mode data --data-mode single --work-url <作品链接> --save-media")

    print("  python3 app_entry.py --mode data --data-mode user --user-url <用户主页链接> --save-excel")

    print("  python3 app_entry.py --mode data --data-mode search --query <关键词> --save-excel")

def open_collect_session_if_requested(config: CollectSessionConfig, args: argparse.Namespace) -> CollectSession | None:

    collect_session = (args.collect_session or "").strip()

    skip_collected = bool(getattr(args, "skip_collected_works", False) and config.mode == "user")

    if not collect_session and not skip_collected:

        return None

    if not collect_session and skip_collected:

        collect_session = build_session_id(config)

    return open_session(

        get_runtime_root(),

        config,

        collect_session,

        resume=args.resume_collect,

        resume_if_exists=skip_collected and not args.resume_collect,

    )

def run_data_mode(args: argparse.Namespace) -> int:

    auth, base_path = init()

    sandbox = bool(getattr(args, "sandbox_output", False)) or None

    base_path = override_output_paths(base_path, args.output_dir or "", sandbox=sandbox)

    data_spider = Data_Spider()

    save_choice = build_save_choice(args.save_media, args.save_excel)

    export_unified = bool(args.save_unified)

    if args.data_mode == "single":

        if not args.work_url:

            raise ValueError("单作品模式需要提供 --work-url")

        normalized_work_url = CurrentBridge.resolve_short_url(args.work_url)

        excel_name = normalized_work_url.split("/")[-1].split("?")[0] or "single_work"

        session_config = CollectSessionConfig(

            mode="single",

            target=normalized_work_url,

            output_dir=args.output_dir or "",

            save_media=args.save_media,

            save_excel=args.save_excel,

            save_unified=export_unified,

            video_quality=args.video_quality,

        )

        session = open_collect_session_if_requested(session_config, args)

        data_spider.spider_some_work(

            auth,

            [normalized_work_url],

            base_path,

            save_choice,

            excel_name=excel_name,

            export_unified=export_unified,

            video_quality=args.video_quality,

            session=session,

        )

        return 0

    if args.data_mode == "user":

        if not args.user_url:

            raise ValueError("用户作品模式需要提供 --user-url")

        normalized_user_url = CurrentBridge.normalize_user_url(args.user_url)

        session_config = CollectSessionConfig(

            mode="user",

            target=normalized_user_url,

            output_dir=args.output_dir or "",

            save_media=args.save_media,

            save_excel=args.save_excel,

            save_unified=export_unified,

            video_quality=args.video_quality,

        )

        session = open_collect_session_if_requested(session_config, args)

        data_spider.spider_user_all_work(

            auth,

            normalized_user_url,

            base_path,

            save_choice,

            export_unified=export_unified,

            video_quality=args.video_quality,

            session=session,

        )

        return 0

    if args.data_mode == "search":

        if not args.query:

            raise ValueError("搜索模式需要提供 --query")

        session_config = CollectSessionConfig(

            mode="search",

            target=args.query,

            output_dir=args.output_dir or "",

            save_media=args.save_media,

            save_excel=args.save_excel,

            save_unified=export_unified,

            video_quality=args.video_quality,

        )

        session = open_collect_session_if_requested(session_config, args)

        data_spider.spider_some_search_work(

            auth,

            args.query,

            20,

            base_path,

            save_choice,

            sort_type='0',

            publish_time='0',

            filter_duration="",

            search_range="0",

            content_type="0",

            export_unified=export_unified,

            video_quality=args.video_quality,

            session=session,

        )

        return 0

    return 1

if __name__ == '__main__':

    """
        此文件为爬虫的入口文件，可以直接运行
        dy_live/server.py 为监听抖音直播的入口文件，可以直接运行
        感谢star和follow
    """

    args = parse_args()

    if args.data_mode:

        raise SystemExit(run_data_mode(args))

    print_direct_run_help()

    raise SystemExit(0)

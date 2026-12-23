# coding=utf-8
"""直播路由：监听管理、长期守候、日志/历史导出与本场洞察。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
import re
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from utils.auth import require_auth
from utils.error_handling import safe_http_error

from api.common import (
    api_profile_http_error,
    api_profile_service,
    content_disposition,
    format_summary,
    resolve_output_dir,
)

router = APIRouter()

# 长期守候管理器单例（lifespan 启动/停止，路由读取）
_live_watch_manager = None
_live_watch_manager_lock = threading.Lock()


def _probe_live_room(room_url: str) -> dict:
    """Probe in a watch worker, with a fresh Cookie and a bounded request."""
    from douyin_get.core.config import load_runtime_config
    from dy_live.server import normalize_live_input
    from services.collect.api import DouyinAPI

    async def fetch():
        async with DouyinAPI(load_runtime_config().dy_live_cookies) as api:
            info = await asyncio.wait_for(api.fetch_live_info(normalize_live_input(room_url)), timeout=20)
            if not isinstance(info, dict):
                return {"state": "unknown", "error": api.last_error or "直播页面未返回可识别状态，请检查 Cookie 或稍后重试"}
            status = str(info.get("room_status", ""))
            # Only the known live/ended states can drive a session boundary.
            # Missing fields, preparing states and changed schemas stay unknown.
            if status == "2" and info.get("room_id"):
                return {"state": "live", "error": ""}
            if status == "4" and info.get("room_id"):
                return {"state": "offline", "error": ""}
            return {"state": "unknown", "error": "直播状态暂时无法确认"}

    try:
        return asyncio.run(fetch())
    except (TimeoutError, OSError, ValueError):
        return {"state": "unknown", "error": "直播状态检测超时或请求失败，请稍后重试"}


def _prepare_live_monitor(req, *, watch: bool = False) -> dict:
    """The manual API and every automatic start share the same validation."""
    from dy_live.server import normalize_live_input

    if watch and (not req.enable_chat or not req.enable_transcribe or req.enable_record or req.asr_engine != "cloud"):
        raise ValueError("长期守候需同时开启弹幕和云端语音转写，并关闭视频录制")
    profile_id, model_id = req.api_profile_id or "", req.api_model_id or ""
    if req.enable_transcribe and req.asr_engine == "cloud":
        from services.api_profiles.models import ProfileValidationError
        from services.asr.cloud_asr import LIVE_CLOUD_UNSUPPORTED_MESSAGE, supports_live_cloud
        try:
            profile, model = api_profile_service().resolve("live_transcribe_cloud", profile_id, model_id)
        except ProfileValidationError as exc:
            raise api_profile_http_error(exc)
        if not supports_live_cloud(profile):
            raise HTTPException(status_code=422, detail=LIVE_CLOUD_UNSUPPORTED_MESSAGE)
        if watch:
            profile_id, model_id = profile.profile_id, model.model_id
    live_id = normalize_live_input(req.room_url)
    config = {name: getattr(req, name) for name in LiveMonitorRequest.model_fields}
    config.update(room_url=f"https://live.douyin.com/{live_id}",
                  api_profile_id=profile_id, api_model_id=model_id,
                  output_dir=resolve_output_dir(req.output_dir, "Downloads/live"))
    return config


def _start_watch_monitor(config: dict) -> str:
    from dy_live.server import add_monitor
    watch_id = config.get("watch_id", "")
    request = LiveMonitorRequest.model_validate(config)
    return add_monitor(**_prepare_live_monitor(request, watch=True), watch_id=watch_id,
                       previous_monitor_id=config.get("previous_monitor_id") or "",
                       restart_interrupted=bool(config.get("restart_interrupted")))


def ensure_watch_manager():
    global _live_watch_manager
    if _live_watch_manager is None:
        with _live_watch_manager_lock:
            if _live_watch_manager is None:
                from services.live_watch import LiveWatchManager
                from dy_live import monitor_registry as registry
                from dy_live.server import monitor_session_state, stop_monitor_session
                from utils.app_paths import get_runtime_root
                _live_watch_manager = LiveWatchManager(
                    get_runtime_root() / "datas" / "live_watches.json",
                    probe=_probe_live_room, start_monitor=_start_watch_monitor,
                    stop_monitor=stop_monitor_session, monitor_state=monitor_session_state,
                    max_watches=registry.MAX_ACTIVE_MONITORS,
                )
    return _live_watch_manager


class LiveMonitorRequest(BaseModel):
    room_url: str = Field("", max_length=2048, description="直播间链接")
    enable_chat: bool = True
    enable_gift: bool = False
    enable_viewer: bool = False
    enable_product: bool = False
    enable_record: bool = False
    enable_transcribe: bool = False
    privacy_mask: bool = False
    asr_engine: str = Field("auto", max_length=20)
    api_profile_id: str | None = Field(None, max_length=100)
    api_model_id: str | None = Field(None, max_length=200)
    speaker_mode: str = Field("all", max_length=20)
    whisper_model: str = Field("", max_length=20, description="粗转模型，空=默认")
    whisper_model_final: str = Field("", max_length=20, description="精转模型，空=默认")
    sherpa_streaming: bool = Field(False, description="sherpa 引擎流式粗转开关")
    output_dir: str = Field("", max_length=500)

    @field_validator("whisper_model", "whisper_model_final")
    @classmethod
    def _check_whisper_model(cls, v: str) -> str:
        from services.asr.config import WHISPER_MODELS
        if v not in WHISPER_MODELS:
            raise ValueError(f"无效的模型: {v}，可选: {', '.join(m for m in WHISPER_MODELS if m)}")
        return v

class LiveWatchRequest(LiveMonitorRequest):
    enable_transcribe: bool = True
    asr_engine: str = Field("cloud", max_length=20)
    interval_seconds: int = Field(60, ge=60, le=3600)


class LiveExportLogsRequest(BaseModel):
    """POST /live/logs/export 请求体：前端以 body 传 monitor_id（为空导出全部房间）。"""
    monitor_id: str | None = Field(None, max_length=100)


_LIVE_INSIGHT_CACHE_MAX = 16
_live_insight_cache: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
_live_insight_cache_lock = threading.Lock()


# Live Monitor API
# ——————————————————————————————————————————

# 直播监听路由级配额直接引用 dy_live.server.MAX_ACTIVE_MONITORS（见 api_live_add_monitor），
# 与 add_monitor 内部兜底保持同一数值（环境变量 DOUYIN_LIVE_MAX_MONITORS 可覆盖）。


@router.get("/live/monitors")
async def api_live_list_monitors(_auth: bool = Depends(require_auth)):
    try:
        from dy_live.server import list_monitors
        monitors = list_monitors()
        return format_summary(monitors or [], 0)
    except Exception as e:
        raise safe_http_error(e, context="live-list-monitors")


@router.post("/live/add")
async def api_live_add_monitor(req: LiveMonitorRequest, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from dy_live import monitor_registry as registry
        from dy_live.server import add_monitor, list_monitors, normalize_live_input
        config = _prepare_live_monitor(req)
        # 路由级限制：同一直播间去重 + 活动监听数上限（P1）
        # room_name 即 normalize_live_input 归一化后的房号/直播 ID，与
        # add_monitor 内部 live_id 同源，可直接用于判重
        # 配额直接读 monitor_registry.MAX_ACTIVE_MONITORS：与 add_monitor 内部兜底同一数值，
        # 避免路由放行后被 server 层以 ValueError 拒绝
        live_id = normalize_live_input(req.room_url)
        monitors = list_monitors()
        for m in monitors:
            if m.get("room_name") == live_id and m.get("status") in ("running", "lost"):
                raise HTTPException(status_code=409, detail="该直播间已在监听中，请勿重复添加")
        active_count = sum(1 for m in monitors if m.get("status") in ("running", "lost"))
        if active_count >= registry.MAX_ACTIVE_MONITORS:
            raise HTTPException(
                status_code=429,
                detail=f"直播监听数量已达上限（{registry.MAX_ACTIVE_MONITORS} 个），请先结束部分监听后再试",
            )
        mid = await asyncio.to_thread(add_monitor, **config)
        return format_summary({"monitor_id": mid, "output_dir": config["output_dir"]}, time.time() - t0)
    except HTTPException:
        raise
    except ValueError as e:
        # normalize_live_input / add_monitor 的参数类错误（非法链接、配额、模型名、录制目录）
        # 文案面向用户，按 422 原样返回，而不是被 safe_http_error 吞成 500
        raise HTTPException(status_code=422, detail=str(e) or "直播监听参数无效")
    except Exception as e:
        raise safe_http_error(e, context="live-add")


@router.delete("/live/remove/{monitor_id}")
async def api_live_remove_monitor(monitor_id: str, _auth: bool = Depends(require_auth)):
    try:
        from dy_live.server import remove_monitor
        if _live_watch_manager is not None:
            paused = await asyncio.to_thread(_live_watch_manager.pause_monitor, monitor_id)
            if paused:
                return format_summary({"status": "paused"}, 0)
        # _finalize_monitor：关 WS、全量读 JSONL 写 CSV、写 sqlite 与状态文件，阻塞可达数秒
        removed = await asyncio.to_thread(remove_monitor, monitor_id)
        if not removed:
            # P1-4:不存在的 monitor 返回 404,而非此前一律 200「removed」
            raise HTTPException(status_code=404, detail="监控不存在或已结束")
        return format_summary({"status": "removed"}, 0)
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="live-remove")


@router.get("/live/watches")
async def api_live_list_watches(_auth: bool = Depends(require_auth)):
    try:
        manager = ensure_watch_manager()
        items = await asyncio.to_thread(manager.list)
        return format_summary({"items": items, **manager.health()}, 0)
    except Exception as exc:
        raise safe_http_error(exc, context="live-watch-list")


@router.post("/live/watches")
async def api_live_create_watch(req: LiveWatchRequest, _auth: bool = Depends(require_auth)):
    try:
        config = _prepare_live_monitor(req, watch=True)
        config["interval_seconds"] = req.interval_seconds
        item = await asyncio.to_thread(ensure_watch_manager().create, config)
        return format_summary(item, 0)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise safe_http_error(exc, context="live-watch-create")


@router.post("/live/watches/{watch_id}/pause")
async def api_live_pause_watch(watch_id: str, _auth: bool = Depends(require_auth)):
    try:
        item = await asyncio.to_thread(ensure_watch_manager().pause, watch_id)
        return format_summary(item, 0)
    except KeyError:
        raise HTTPException(status_code=404, detail="守候任务不存在")
    except Exception as exc:
        raise safe_http_error(exc, context="live-watch-pause")


@router.post("/live/watches/{watch_id}/resume")
async def api_live_resume_watch(watch_id: str, _auth: bool = Depends(require_auth)):
    try:
        manager = ensure_watch_manager()
        item = next((item for item in manager.list() if item["id"] == watch_id), None)
        if item is None:
            raise KeyError(watch_id)
        _prepare_live_monitor(LiveMonitorRequest.model_validate(item["config"]), watch=True)
        resumed = await asyncio.to_thread(manager.resume, watch_id)
        return format_summary(resumed, 0)
    except KeyError:
        raise HTTPException(status_code=404, detail="守候任务不存在")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise safe_http_error(exc, context="live-watch-resume")


@router.delete("/live/watches/{watch_id}")
async def api_live_delete_watch(watch_id: str, _auth: bool = Depends(require_auth)):
    try:
        removed = await asyncio.to_thread(ensure_watch_manager().delete, watch_id)
        if not removed:
            raise HTTPException(status_code=404, detail="守候任务不存在")
        return format_summary({"status": "deleted"}, 0)
    except KeyError:
        raise HTTPException(status_code=404, detail="守候任务不存在")
    except Exception as exc:
        raise safe_http_error(exc, context="live-watch-delete")


@router.get("/live/export")
async def api_live_export(_auth: bool = Depends(require_auth)):
    """导出直播间监控数据为 CSV。"""
    from fastapi.responses import PlainTextResponse
    from dy_live.server import get_live_export_filename, list_monitors
    try:
        monitors = list_monitors()
        if not monitors:
            return PlainTextResponse("暂无监控数据", status_code=404)
        import csv, io
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["监控ID", "房间号/链接", "状态", "运行时长", "开始时间"])
        for m in monitors:
            writer.writerow([
                m.get("id", ""),
                m.get("room_url", ""),
                m.get("status", ""),
                m.get("uptime", ""),
                m.get("started_at", ""),
            ])
        return PlainTextResponse(
            output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": content_disposition(get_live_export_filename(content_type="监控列表"))},
        )
    except Exception as e:
        raise safe_http_error(e, context="live-export")


@router.get("/live/logs")
async def api_live_all_logs(
    limit: int = Query(300, ge=1, le=300),
    monitor_id: str | None = Query(None, max_length=100),
    before: str | None = Query(None, max_length=200),
    _auth: bool = Depends(require_auth),
):
    """Return the latest log window or one older, time-cursor based page."""
    try:
        from dy_live.server import get_paged_monitor_logs
        # 翻旧页时 _read_historical_logs 会全量读入所有日志段，必须离开事件循环线程
        logs, next_before, has_more = await asyncio.to_thread(
            get_paged_monitor_logs,
            limit=limit,
            monitor_id=monitor_id,
            before=before,
        )
        return format_summary({
            "logs": logs,
            "count": len(logs),
            "next_before": next_before,
            "has_more": has_more,
        }, 0)
    except Exception as e:
        raise safe_http_error(e, context="live-all-logs")


@router.post("/live/logs/export")
async def api_live_export_logs(
    req: LiveExportLogsRequest | None = None,
    monitor_id: str | None = Query(None, max_length=100),
    _auth: bool = Depends(require_auth),
):
    """Stream all persisted live logs as CSV, independent of the UI page size.

    前端（React 工作台）以 JSON body ``{"monitor_id": ...}`` 指定房间，
    body 优先；查询串 ``?monitor_id=`` 仅为旧调用方兼容。两者都为空时导出全部房间。
    """
    if req is not None and req.monitor_id:
        monitor_id = req.monitor_id
    try:
        import csv
        import io
        from dy_live.server import (
            get_log_export_filename,
            iter_persisted_monitor_logs,
            LIVE_LOG_CSV_HEADERS,
            live_log_csv_row,
        )
        filename = await asyncio.to_thread(get_log_export_filename, monitor_id)

        def csv_stream():
            output = io.StringIO()
            writer = csv.writer(output, lineterminator="\n")
            output.write("\ufeff")
            writer.writerow(LIVE_LOG_CSV_HEADERS)
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)
            for record in iter_persisted_monitor_logs(monitor_id=monitor_id):
                writer.writerow(live_log_csv_row(record))
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)

        return StreamingResponse(
            csv_stream(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": content_disposition(filename)},
        )
    except Exception as e:
        raise safe_http_error(e, context="live-export-logs")


@router.get("/live/logs/{monitor_id}")
async def api_live_logs(monitor_id: str, _auth: bool = Depends(require_auth)):
    """获取指定监控的监听日志。"""
    try:
        from dy_live.server import get_monitor_logs
        logs = await asyncio.to_thread(get_monitor_logs, monitor_id)
        return format_summary({"logs": logs, "count": len(logs)}, 0)
    except Exception as e:
        raise safe_http_error(e, context="live-logs")


# ——— 历史回放:进行中/已结束场次的弹幕与语音转写浏览 ———
_HISTORY_MONITOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@router.get("/live/history/sessions")
async def api_live_history_sessions(
    q: str = Query("", max_length=100),
    _auth: bool = Depends(require_auth),
):
    """按 monitor_id 聚合的历史场次列表(房号/起止/文件数/是否进行中)。"""
    try:
        from dy_live.server import list_history_sessions
        sessions = await asyncio.to_thread(list_history_sessions, query=q)
        return format_summary({"sessions": sessions, "count": len(sessions)}, 0)
    except Exception as e:
        raise safe_http_error(e, context="live-history-sessions")


@router.get("/live/history/{monitor_id}/records")
async def api_live_history_records(
    monitor_id: str,
    kind: str = Query("all"),
    limit: int = Query(300, ge=1, le=500),
    before: str | None = Query(None, max_length=120),
    q: str = Query("", max_length=100),
    _auth: bool = Depends(require_auth),
):
    """分页读取任一场次的历史记录:kind=all|chat|transcript|product,before 为时间游标。"""
    if not _HISTORY_MONITOR_ID_RE.match(monitor_id):
        raise HTTPException(status_code=400, detail="无效的 monitor_id")
    if kind not in ("all", "chat", "transcript", "product"):
        raise HTTPException(status_code=400, detail="kind 仅支持 all/chat/transcript/product")
    try:
        from dy_live.server import get_history_records
        records, next_before, has_more = await asyncio.to_thread(
            get_history_records,
            monitor_id,
            kind=kind,
            limit=limit,
            before=before,
            query=q,
        )
        return format_summary({
            "logs": records,
            "count": len(records),
            "next_before": next_before,
            "has_more": has_more,
        }, 0)
    except Exception as e:
        raise safe_http_error(e, context="live-history-records")


@router.get("/live/history/{monitor_id}/export")
async def api_live_history_export(
    monitor_id: str,
    kind: str = Query("all"),
    q: str = Query("", max_length=100),
    _auth: bool = Depends(require_auth),
):
    """流式导出历史回放记录为 CSV(跟随当前类型/关键词过滤)。"""
    if not _HISTORY_MONITOR_ID_RE.match(monitor_id):
        raise HTTPException(status_code=400, detail="无效的 monitor_id")
    if kind not in ("all", "chat", "transcript", "product"):
        raise HTTPException(status_code=400, detail="kind 仅支持 all/chat/transcript/product")
    try:
        import csv
        import io
        from dy_live.server import LIVE_LOG_CSV_HEADERS, get_live_export_filename, iter_history_records, live_log_csv_row

        content_type = {"all": "全部记录", "chat": "弹幕", "transcript": "语音转写", "product": "商品"}[kind]
        filename = await asyncio.to_thread(get_live_export_filename, monitor_id, content_type)

        def csv_stream():
            output = io.StringIO()
            writer = csv.writer(output, lineterminator="\n")
            output.write("\ufeff")
            writer.writerow(LIVE_LOG_CSV_HEADERS)
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)
            for record in iter_history_records(monitor_id, kind=kind, query=q):
                writer.writerow(live_log_csv_row(record))
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)

        return StreamingResponse(
            csv_stream(),
            media_type="text/csv",
            headers={"Content-Disposition": content_disposition(filename)},
        )
    except Exception as e:
        raise safe_http_error(e, context="live-history-export")


def _active_monitor_ids() -> list[str]:
    """当前活跃直播间 ID，用于拒绝误触发的多场次聚合分析。"""
    from dy_live import monitor_registry as registry

    with registry.lock:
        return sorted(str(mid) for mid in registry.monitors if str(mid))


def _insight_log_paths(monitor_id: str | None) -> list:
    """收集本场洞察要读取的日志段。

    活跃场次取注册表登记的 log_path 并展开轮转归档段；已停止的场次在注册表
    没有条目时退回磁盘 glob 兜底。读取前先 flush 活跃句柄，保证看到最新数据。
    """
    from dy_live import monitor_registry as registry
    from dy_live.log_format import log_segments
    from dy_live.log_store import flush_handle

    if monitor_id and not registry.is_safe_monitor_id(monitor_id):
        return []

    paths: list = []
    seen: set = set()

    def _add(base) -> None:
        for segment in log_segments(base):
            if segment in seen or not segment.is_file() or segment.name.endswith(".tmp"):
                continue
            seen.add(segment)
            paths.append(segment)

    with registry.lock:
        active = [
            Path(info["log_path"])
            for mid, info in registry.monitors.items()
            if info.get("log_path") and (monitor_id is None or mid == monitor_id)
        ]
    for path in active:
        _add(path)

    if monitor_id and not active and registry.logs_dir.is_dir():
        for path in sorted(registry.logs_dir.glob(f"*_{monitor_id}.jsonl*")):
            if path.is_file() and not path.name.endswith(".tmp"):
                _add(path)

    flush_handle()
    return paths


def _load_insights_window(monitor_id: str | None, limit: int):
    """收集日志路径并加载洞察窗口（在线程池执行，含磁盘读取）。"""
    from utils.live_insights import load_records_for_insights_with_meta

    return load_records_for_insights_with_meta(
        _insight_log_paths(monitor_id), limit, monitor_id=monitor_id
    )


@router.get("/insights/live")
async def api_live_insights(
    monitor_id: str | None = Query(None, max_length=100),
    limit: int = Query(20000, ge=100, le=50000),
    aggregate: bool = Query(False),
    _auth: bool = Depends(require_auth),
):
    """Generate rule-based live session insights (sentiment, topics, evidence)."""
    t0 = time.time()
    try:
        from utils.live_insights import analyze_live_records

        active_monitor_ids = await asyncio.to_thread(_active_monitor_ids)
        if monitor_id is None and len(active_monitor_ids) > 1 and not aggregate:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "monitor_id_required",
                    "message": "检测到多个活跃直播间，请先选择具体直播间；如需聚合请显式传 aggregate=true。",
                    "monitor_ids": active_monitor_ids,
                },
            )

        # 日志加载与规则重计算都是 CPU/IO 密集操作，放到线程池避免阻塞事件循环
        records, load_meta = await asyncio.to_thread(_load_insights_window, monitor_id, limit)
        selected_monitor_ids = [monitor_id] if monitor_id else active_monitor_ids
        if not records:
            empty_payload = {
                "empty": True,
                "message": "暂无可用直播日志，请先监听并产生弹幕后再生成洞察。",
                "monitor_id": monitor_id or "",
                "monitor_ids": selected_monitor_ids,
                "aggregate": bool(aggregate and len(selected_monitor_ids) > 1),
                "method": "rule_lexicon_v2",
                "analysis_version": "rule_lexicon_v2",
                "confidence": 0.0,
                "confidence_label": "低",
                "sample": {"total_events": 0, "chat_count": 0},
                "sentiment": {
                    "positive": 0, "neutral": 0, "negative": 0,
                    "positive_ratio": 0, "neutral_ratio": 0, "negative_ratio": 0,
                    "timeline": [], "evidence": {"positive": [], "negative": [], "neutral": []},
                },
                "topics": [],
                "gifts": [],
                "highlights": ["暂无样本。"],
                "limitations": ["需要至少若干条弹幕日志才能生成有效洞察。"],
                "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "data_until": "",
                "window_start": "",
                "window_end": "",
                **load_meta,
            }
            empty_payload.pop("source_signature", None)
            return format_summary(empty_payload, time.time() - t0)

        cache_key = (monitor_id or "", bool(aggregate), int(limit), load_meta.get("source_signature", ""))
        with _live_insight_cache_lock:
            cached_payload = _live_insight_cache.get(cache_key)
            if cached_payload is not None:
                _live_insight_cache.move_to_end(cache_key)
                payload = deepcopy(cached_payload)
            else:
                payload = None
        if payload is None:
            payload = await asyncio.to_thread(analyze_live_records, records, monitor_id=monitor_id)
            with _live_insight_cache_lock:
                _live_insight_cache[cache_key] = deepcopy(payload)
                _live_insight_cache.move_to_end(cache_key)
                while len(_live_insight_cache) > _LIVE_INSIGHT_CACHE_MAX:
                    _live_insight_cache.popitem(last=False)
        payload["empty"] = False
        payload["analysis_version"] = payload.get("method", "rule_lexicon_v2")
        # Completion time, rather than the time before disk IO/analysis.
        payload["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        payload["data_until"] = (payload.get("sample") or {}).get("time_end", "")
        payload["window_start"] = (payload.get("sample") or {}).get("time_start", "")
        payload["window_end"] = payload["data_until"]
        payload.update(load_meta)
        payload.pop("source_signature", None)
        payload["aggregate"] = bool(payload.get("aggregate") or (aggregate and len(payload.get("monitor_ids", [])) > 1))
        return format_summary(payload, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="live-insights")


# ——— AI 精析(可选云端能力):冷却节流,防重复点击烧 token ———
_AI_INSIGHT_COOLDOWN_SEC = 30
_ai_insight_last_call: dict[str, float] = {}
_ai_insight_lock = threading.Lock()


class AiInsightRequest(BaseModel):
    monitor_id: str | None = Field(None, max_length=100)
    limit: int = Field(20000, ge=100, le=50000)
    aggregate: bool = Field(False, description="是否显式聚合多个活跃直播间")
    api_profile_id: str | None = Field(None, max_length=100)
    api_model_id: str | None = Field(None, max_length=200)
    # 服务端强制 consent：用户必须显式同意将弹幕（昵称脱敏后）发送至云端
    consent: bool = Field(False, description="用户是否同意将弹幕发送至云端 AI")


@router.get("/insights/live/ai/status")
async def api_live_insights_ai_status(_auth: bool = Depends(require_auth)):
    """AI 精析配置状态(不回传 key,仅 configured/model)。"""
    from services.live_insight_config import get_llm_config

    cfg = get_llm_config()
    return format_summary({
        "configured": cfg is not None,
        "model": cfg.model if cfg else "",
        "display_name": cfg.display_name if cfg else "",
        "profile_id": cfg.profile_id if cfg else "",
    }, 0)


@router.post("/insights/live/ai")
async def api_live_insights_ai(req: AiInsightRequest, _auth: bool = Depends(require_auth)):
    """云端 AI 弹幕精析:手动触发,昵称脱敏上传,标注结果只随响应返回、不落盘。"""
    t0 = time.time()
    try:
        from services.live_insight_config import get_llm_config
        from utils.llm_insights import generate_ai_insights

        active_monitor_ids = await asyncio.to_thread(_active_monitor_ids)
        if req.monitor_id is None and len(active_monitor_ids) > 1 and not req.aggregate:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "monitor_id_required",
                    "message": "检测到多个活跃直播间，请先选择具体直播间；如需聚合请显式传 aggregate=true。",
                    "monitor_ids": active_monitor_ids,
                },
            )

        # 服务端强制 consent：缺失或 false 一律 400，防止前端遗漏时数据外发
        if not req.consent:
            raise HTTPException(
                status_code=400,
                detail="必须勾选同意后，弹幕（昵称脱敏）才会发送至云端 AI。",
            )
        cfg = get_llm_config(req.api_profile_id or "", req.api_model_id or "")
        if cfg is None:
            raise HTTPException(
                status_code=400,
                detail="未配置云端模型：请到“配置 API”新增 API、模型和凭证。",
            )
        cooldown_key = req.monitor_id or "all"
        now = time.time()
        with _ai_insight_lock:
            last_call = _ai_insight_last_call.get(cooldown_key, 0.0)
            if now - last_call < _AI_INSIGHT_COOLDOWN_SEC:
                wait = int(_AI_INSIGHT_COOLDOWN_SEC - (now - last_call)) + 1
                raise HTTPException(status_code=429, detail=f"AI 精析冷却中，请 {wait} 秒后重试。")
            _ai_insight_last_call[cooldown_key] = now
        records, load_meta = await asyncio.to_thread(
            _load_insights_window, req.monitor_id, req.limit
        )
        if not records:
            with _ai_insight_lock:
                _ai_insight_last_call.pop(cooldown_key, None)  # 无数据不占用冷却
            raise HTTPException(status_code=400, detail="暂无可用直播日志，请先监听并产生弹幕。")
        try:
            result = await generate_ai_insights(records, cfg, monitor_id=req.monitor_id)
        except Exception:
            with _ai_insight_lock:
                _ai_insight_last_call.pop(cooldown_key, None)  # 调用失败不占用冷却
            raise
        if result["sampled_count"] == 0:
            with _ai_insight_lock:
                _ai_insight_last_call.pop(cooldown_key, None)
            raise HTTPException(status_code=400, detail="日志中暂无弹幕文本，无法进行 AI 精析。")
        result.update(load_meta)
        result["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        selected_monitor_ids = [req.monitor_id] if req.monitor_id else active_monitor_ids
        result["monitor_ids"] = sorted({str(mid) for mid in selected_monitor_ids if mid})
        result["monitor_count"] = len(result["monitor_ids"])
        result["aggregate"] = bool(req.aggregate and result["monitor_count"] > 1)
        result.pop("source_signature", None)
        return format_summary(result, time.time() - t0)
    except Exception as e:
        import httpx

        if isinstance(e, httpx.HTTPError):
            raise safe_http_error(e, status_code=502, context="live-insights-ai-upstream")
        raise safe_http_error(e, context="live-insights-ai")



@router.get("/live/transcript/{monitor_id}")
async def api_live_transcript(
    monitor_id: str,
    after: float = Query(0, description="仅返回此时间戳之后的记录（Unix timestamp）"),
    cursor: str | None = Query(None, max_length=200, description="稳定增量游标"),
    update_cursor: str | None = Query(None, max_length=200, description="精转改写记录的增量游标"),
    limit: int = Query(200, ge=1, le=500, description="单次最多返回的语音记录数"),
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from dy_live.server import get_transcript
        # JSONL 增量回读会触及归档段和磁盘，不能在 async 事件循环中同步扫描。
        data = await asyncio.to_thread(
            get_transcript,
            monitor_id,
            after=after,
            cursor=cursor,
            update_cursor=update_cursor,
            limit=limit,
        )
        return format_summary(data, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="live-transcript")


@router.get("/live/transcript/{monitor_id}/download")
async def api_live_transcript_download(
    monitor_id: str,
    fmt: str = Query("txt", alias="format", max_length=10),
    _auth: bool = Depends(require_auth),
):
    try:
        from dy_live.server import get_live_export_filename, get_transcript_file
        file_path = await asyncio.to_thread(get_transcript_file, monitor_id, fmt)
        if not file_path or not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="文稿不存在")
        filename = await asyncio.to_thread(get_live_export_filename, monitor_id, "最终文稿", Path(file_path).suffix[1:])
        return FileResponse(
            file_path,
            filename=filename,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": content_disposition(filename)},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="live-transcript-download")


@router.get("/live/transcript/{monitor_id}/export")
async def api_live_transcript_export(
    monitor_id: str,
    fmt: str = Query("txt", alias="format", max_length=10),
    _auth: bool = Depends(require_auth),
):
    """导出实时转写结果（无需精转完成），支持 csv/txt/md。"""
    try:
        from dy_live.server import collect_transcript_records, get_live_export_filename
        from dy_live.transcript_writers import render_csv, render_md, render_txt

        fmt = fmt.strip().lower()
        if fmt not in ("csv", "txt", "md"):
            raise HTTPException(status_code=422, detail=f"不支持的格式: {fmt}，可选 csv/txt/md")

        try:
            records = await asyncio.to_thread(collect_transcript_records, monitor_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="监控不存在或已结束")
        if not records:
            raise HTTPException(status_code=404, detail="暂无转写记录可导出")

        meta = {
            "room_name": monitor_id,
            "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "engine": records[-1].get("engine", ""),
            "mode": "realtime",
        }
        if fmt == "csv":
            content = render_csv(records).encode("utf-8-sig")  # Excel 兼容
            media_type = "text/csv; charset=utf-8"
        elif fmt == "md":
            content = render_md(records, meta).encode("utf-8")
            media_type = "text/markdown; charset=utf-8"
        else:
            content = render_txt(records).encode("utf-8")
            media_type = "text/plain; charset=utf-8"

        filename = await asyncio.to_thread(get_live_export_filename, monitor_id, "实时文稿", fmt)
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": content_disposition(filename)},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="live-transcript-export")


@router.post("/live/transcript/{monitor_id}/finalize")
async def api_live_transcript_finalize(
    monitor_id: str,
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from dy_live.server import trigger_final_transcribe
        if _live_watch_manager is not None:
            paused = await asyncio.to_thread(_live_watch_manager.pause_monitor, monitor_id)
            if paused:
                return format_summary({"monitor_id": monitor_id, "status": "finalizing"}, time.time() - t0)
        result = await asyncio.to_thread(trigger_final_transcribe, monitor_id)
        return format_summary(result, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="live-transcript-finalize")


@router.patch("/live/transcript/{monitor_id}/speaker-mode")
async def api_live_speaker_mode(
    monitor_id: str,
    mode: str = Query(..., max_length=20),
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        from dy_live.server import switch_speaker_mode
        result = switch_speaker_mode(monitor_id, mode)
        return format_summary(result, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="live-speaker-mode")


@router.patch("/live/transcript/{monitor_id}/streaming-mode")
async def api_live_streaming_mode(
    monitor_id: str,
    enabled: bool = Query(...),
    _auth: bool = Depends(require_auth),
):
    """热切换 sherpa 流式粗转开关（无需重启监控）。"""
    t0 = time.time()
    try:
        from dy_live.server import set_sherpa_streaming
        result = set_sherpa_streaming(monitor_id, enabled)
        return format_summary(result, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="live-streaming-mode")


def start_watch_manager() -> None:
    """lifespan 启动时拉起长期守候调度。"""
    ensure_watch_manager().start()


def stop_watch_manager() -> None:
    """停止守候调度；须在停止各 monitor 之前调用。"""
    if _live_watch_manager is not None:
        _live_watch_manager.stop()


def finalize_watch_manager() -> None:
    """monitor 全部收尾后刷新活动标记并释放单例。"""
    global _live_watch_manager
    if _live_watch_manager is not None:
        _live_watch_manager.list()
    _live_watch_manager = None

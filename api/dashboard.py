# coding=utf-8
"""运行总览路由：聚合 Cookie 状态、采集/直播/转写模块统计与最近活动。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi import APIRouter, Depends

from utils.app_paths import get_runtime_root
from utils.auth import require_auth

from services.collect import progress_registry

from api.common import format_summary
from api.runtime import ensure_transcribe_store

router = APIRouter()


_datas_file_count_cache: dict[str, float | int] = {"value": 0, "expires_at": 0.0}
_DATAS_COUNT_TTL_SEC = 45.0
_DATAS_COUNT_MAX_FILES = 50_000
_DATAS_COUNT_MAX_DEPTH = 8


def _count_datas_files(datas_dir: Path) -> int:
    """Count files under datas/ with depth and total caps."""
    if not datas_dir.is_dir():
        return 0
    root_parts = len(datas_dir.resolve().parts)
    count = 0
    for path in datas_dir.rglob("*"):
        try:
            if len(path.parts) - root_parts > _DATAS_COUNT_MAX_DEPTH:
                continue
            if path.is_file():
                count += 1
                if count >= _DATAS_COUNT_MAX_FILES:
                    return count
        except OSError:
            continue
    return count


def _count_datas_files_cached() -> int:
    now = time.time()
    if now < float(_datas_file_count_cache.get("expires_at", 0.0)):
        return int(_datas_file_count_cache.get("value", 0))
    datas_dir = get_runtime_root() / "datas"
    count = _count_datas_files(datas_dir)
    _datas_file_count_cache["value"] = count
    _datas_file_count_cache["expires_at"] = now + _DATAS_COUNT_TTL_SEC
    return count



_MODULE_PAGES = {
    "fetch": ("数据抓取", "progress"),
    "live": ("直播监听", "live"),
    "transcribe": ("音频转写", "transcribe"),
}


def _short_text(value: str, limit: int = 60) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _transcribe_display_name(source: dict) -> str:
    """转写任务展示名：优先 display_name，其次路径 basename，绝不出现在聚合结果中的绝对路径。"""
    try:
        if str(source.get("display_name") or "").strip():
            return _short_text(source["display_name"])
        from pathlib import Path
        for key in ("path", "resolved_path"):
            raw = str(source.get(key) or "")
            if raw.strip():
                return _short_text(Path(raw).name)
    except Exception:
        pass
    return "未知来源"


def _dashboard_cookie_status(cookie_info: dict) -> dict:
    """Cookie 状态三态计算：ok（≥7 天）/ warn（7 天内到期）/ expired / missing。"""
    if not cookie_info.get("available"):
        return {"available": False, "cookie_count": 0, "expiry": "", "status": "missing", "days_left": None}
    from datetime import datetime

    expiry_text = str(cookie_info.get("expiry") or "").strip()
    try:
        expiry = datetime.strptime(expiry_text, "%Y-%m-%d %H:%M")
        days_left = (expiry - datetime.now()).total_seconds() / 86400.0
        status = "ok" if days_left >= 7 else ("warn" if days_left >= 0 else "expired")
        return {
            "available": True,
            "cookie_count": int(cookie_info.get("cookie_count") or 0),
            "expiry": expiry_text,
            "status": status,
            "days_left": round(days_left, 1),
        }
    except (ValueError, TypeError):
        # 会话 Cookie 无有效期，无法判断过期，视为正常
        return {
            "available": True,
            "cookie_count": int(cookie_info.get("cookie_count") or 0),
            "expiry": "",
            "status": "ok",
            "days_left": None,
        }


def _dashboard_fetch_module() -> dict:
    """数据抓取：采集进度注册表（内存）统计。"""
    result = {"key": "fetch", "label": _MODULE_PAGES["fetch"][0], "page": _MODULE_PAGES["fetch"][1],
              "total": 0, "running": 0, "done": 0, "failed": 0, "active": []}
    running_items = []
    for col in progress_registry.snapshot():
        status = col.get("status")
        if status == "running":
            result["running"] += 1
            running_items.append(col)
        elif status == "completed":
            result["done"] += 1
        elif status == "error":
            result["failed"] += 1
    result["total"] = result["running"] + result["done"] + result["failed"]
    running_items.sort(key=lambda item: item.get("start_time") or 0, reverse=True)
    for col in running_items[:4]:
        result["active"].append({
            "name": _short_text(col.get("target", "")),
            "type": str(col.get("type") or "single"),
            "progress": int(col.get("progress") or 0),
            "elapsed_sec": int(col.get("elapsed_sec") or 0),
            "status": "running",
        })
    return result


def _dashboard_live_module() -> dict:
    """直播监听：运行中监控会话统计。"""
    result = {"key": "live", "label": _MODULE_PAGES["live"][0], "page": _MODULE_PAGES["live"][1],
              "total": 0, "running": 0, "done": 0, "failed": 0, "active": []}
    try:
        from dy_live.server import list_monitors
        monitors = list_monitors()
    except Exception:
        monitors = []
    for monitor in monitors:
        status = str(monitor.get("status") or "stopped")
        result["total"] += 1
        if status in ("running", "lost"):
            result["running"] += 1
            result["active"].append({
                "name": _short_text(monitor.get("room_name") or monitor.get("room_url") or ""),
                "uptime": str(monitor.get("uptime") or ""),
                "viewer_count": int(monitor.get("viewer_count") or 0),
                "status": status,
            })
        else:
            result["done"] += 1
    result["active"] = result["active"][:4]
    return result


def _dashboard_transcribe_module() -> dict:
    """音频转写：转写任务存储统计（非终态即进行中）。"""
    result = {"key": "transcribe", "label": _MODULE_PAGES["transcribe"][0], "page": _MODULE_PAGES["transcribe"][1],
              "total": 0, "running": 0, "done": 0, "failed": 0, "active": []}
    try:
        store = ensure_transcribe_store()
        items = store.list_tasks(limit=200)["items"]
    except Exception:
        items = []
    terminal = {"done", "failed", "cancelled", "interrupted"}
    for item in items:
        status = str(item.get("status") or "pending")
        result["total"] += 1
        if status in terminal:
            if status in ("done", "cancelled"):
                result["done"] += 1
            else:
                result["failed"] += 1
        else:
            result["running"] += 1
            result["active"].append({
                "name": _transcribe_display_name(item.get("source") or {}),
                "progress": round(float(item.get("progress") or 0) * 100),
                "status": status,
            })
    result["active"] = result["active"][:4]
    return result


def _dashboard_recent() -> list[dict]:
    """跨模块最近活动：终态采集/批量/转写合并，按时间倒序取 8 条。"""
    from datetime import datetime

    recent: list[dict] = []

    def push(ts: float, module: str, status: str, title: str) -> None:
        if ts <= 0:
            return
        recent.append({"ts": int(ts), "module": module, "status": status, "title": _short_text(title)})

    for col in progress_registry.snapshot():
        if col.get("status") in ("completed", "error"):
            push(float(col.get("start_time") or 0), "fetch",
                 "done" if col.get("status") == "completed" else "failed",
                 col.get("target", ""))

    try:
        store = ensure_transcribe_store()
        items = store.list_tasks(limit=200)["items"]
    except Exception:
        items = []
    for item in items:
        status = str(item.get("status") or "")
        if status not in ("done", "failed", "cancelled", "interrupted"):
            continue
        finished = item.get("finished_at") or item.get("updated_at") or ""
        try:
            ts = datetime.fromisoformat(str(finished)).timestamp()
        except (ValueError, TypeError):
            ts = 0.0
        push(ts, "transcribe", "done" if status in ("done", "cancelled") else "failed",
             _transcribe_display_name(item.get("source") or {}))

    recent.sort(key=lambda item: item["ts"], reverse=True)
    return recent[:8]


def _dashboard_overview() -> dict:
    """聚合首页全部业务数据；单个来源失败不影响整体。"""
    overview: dict = {}

    cookie_info = {}
    try:
        from cookie.get_douyin_cookie import get_cookie_status
        cookie_info = get_cookie_status()
    except Exception:
        pass
    overview["cookie"] = _dashboard_cookie_status(cookie_info)

    today = {"ops": 0, "new": 0}
    try:
        from services.history_db import HistoryDatabase
        db = HistoryDatabase()
        try:
            stats = db.get_stats()
        finally:
            # _dashboard_overview 运行在线程池线程中，连接在线程内释放
            db.close_thread_conn()
        today = {"ops": int(stats.get("today_ops") or 0), "new": int(stats.get("today_new") or 0)}
    except Exception:
        pass
    overview["today"] = today

    storage = {"file_count": _count_datas_files_cached(), "disk_free_gb": 0.0, "disk_total_gb": 0.0}
    try:
        import shutil
        from utils.app_paths import get_runtime_root
        usage = shutil.disk_usage(get_runtime_root())
        storage["disk_free_gb"] = round(usage.free / (1024 ** 3), 1)
        storage["disk_total_gb"] = round(usage.total / (1024 ** 3), 1)
    except Exception:
        pass
    overview["storage"] = storage

    engines = {"asr_ready": False, "asr_mode": "", "live_insight_ready": False, "transcribe_cloud_ready": False}
    try:
        from services.transcribe.engine_factory import get_engine_capabilities
        caps = get_engine_capabilities()
        engines["asr_ready"] = bool(
            caps.get("engines", {}).get("sherpa", {}).get("ready")
            or caps.get("engines", {}).get("whisper", {}).get("ready")
        )
        engines["asr_mode"] = str(caps.get("recommended_engine") or "")
    except Exception:
        pass
    try:
        from services.api_profiles import get_api_profile_service
        service = get_api_profile_service()
        engines["live_insight_ready"] = bool(service.model_options("live_insight"))
        engines["transcribe_cloud_ready"] = bool(service.model_options("transcribe_cloud"))
    except Exception:
        pass
    overview["engines"] = engines

    overview["modules"] = [
        _dashboard_fetch_module(),
        _dashboard_live_module(),
        _dashboard_transcribe_module(),
    ]
    overview["recent"] = _dashboard_recent()
    return overview


@router.get("/dashboard")
async def api_dashboard(_auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        overview = await asyncio.to_thread(_dashboard_overview)
    except Exception:
        overview = {}
    cookie = overview.get("cookie", {})
    storage = overview.get("storage", {})
    # 兼容旧字段（前端旧版/测试仍引用）
    return format_summary({
        "cookie_available": cookie.get("available", False),
        "cookie_message": f"已配置，{cookie.get('cookie_count', 0)} 条 cookie" if cookie.get("available") else "Cookie 未配置",
        "datas_file_count": storage.get("file_count", 0),
        # 不泄露运行根目录绝对路径，仅返回相对标识
        "runtime_root": "runtime",
        "status": "running",
        "overview": overview,
    }, time.time() - t0)



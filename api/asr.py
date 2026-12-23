# coding=utf-8
"""ASR 状态查询与模型预下载路由。"""

from __future__ import annotations

import asyncio
import sys
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from utils.auth import require_auth
from utils.error_handling import safe_http_error

from api.common import format_summary

router = APIRouter()



@router.get("/asr/status")
async def api_asr_status(_auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from services.asr.probe import get_asr_status
        return format_summary(get_asr_status(), time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="asr-status")


class DownloadModelRequest(BaseModel):
    model: str = Field(..., max_length=40, description="模型名: tiny/base/small/medium/large-v3/large-v3-turbo，或 sherpa-sense-voice/sherpa-streaming-paraformer/sherpa-vad")


# 模块级 per-model 下载去重：同一模型并发请求只启动一次后台下载
_ASR_DOWNLOAD_INFLIGHT: dict[str, float] = {}
_ASR_DOWNLOAD_STATE_LOCK = threading.Lock()
# asyncio 只保留任务的弱引用；不持有强引用时任务可能在中途被回收。
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _track_background_task(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def _asr_download_in_background(model: str, download_fn) -> None:
    """在后台线程中执行模型下载，结束后从去重表移除。"""
    try:
        await asyncio.to_thread(download_fn)
    except Exception as exc:
        print(f"[asr] 模型 {model} 后台下载失败: {exc}", file=sys.stderr)
    finally:
        with _ASR_DOWNLOAD_STATE_LOCK:
            _ASR_DOWNLOAD_INFLIGHT.pop(model, None)


def _asr_start_download(model: str, download_fn) -> bool:
    """登记后台下载任务；若同模型已在下载中则返回 False（去重）。"""
    with _ASR_DOWNLOAD_STATE_LOCK:
        if _ASR_DOWNLOAD_INFLIGHT.get(model):
            return False
        _ASR_DOWNLOAD_INFLIGHT[model] = time.time()
    _track_background_task(asyncio.create_task(_asr_download_in_background(model, download_fn)))
    return True


@router.post("/asr/download-model")
async def api_asr_download_model(req: DownloadModelRequest, _auth: bool = Depends(require_auth)):
    """预下载指定 ASR 模型到本地缓存。已缓存则跳过；未缓存则启动后台下载并立即返回。"""
    t0 = time.time()
    try:
        from services.asr.local_whisper import preload_model, is_model_cached
        from services.asr.config import ASRConfig, WHISPER_MODELS

        model = req.model.strip()

        # sherpa-onnx 模型走独立下载路径
        if model.startswith("sherpa-"):
            from services.asr.providers.sherpa_onnx import (
                SHERPA_MODEL_URLS, is_sherpa_model_cached, preload_sherpa_model,
            )
            if model not in SHERPA_MODEL_URLS:
                raise HTTPException(
                    status_code=422,
                    detail=f"无效的模型: {model}，可选: {', '.join(SHERPA_MODEL_URLS)}",
                )
            cfg = ASRConfig.from_env()
            if is_sherpa_model_cached(model, cfg):
                return format_summary({
                    "model": model, "cached": True, "downloaded": False,
                    "message": f"模型 {model} 已在本地缓存中",
                }, time.time() - t0)
            if not _asr_start_download(model, lambda: preload_sherpa_model(model, cfg)):
                return format_summary({
                    "model": model, "cached": False, "downloaded": False,
                    "message": f"模型 {model} 已在后台下载中，请稍后重试",
                }, time.time() - t0)
            return format_summary({
                "model": model, "cached": False, "downloaded": False,
                "message": f"模型 {model} 后台下载已启动，完成后可再次调用本接口确认",
            }, time.time() - t0)

        if model not in WHISPER_MODELS or not model:
            raise HTTPException(
                status_code=422,
                detail=f"无效的模型: {model}，可选: {', '.join(m for m in WHISPER_MODELS if m)}",
            )

        models_dir = ASRConfig.from_env().models_dir
        already_cached = is_model_cached(model, models_dir)

        if already_cached:
            elapsed = time.time() - t0
            return format_summary({
                "model": model,
                "cached": True,
                "downloaded": False,
                "message": f"模型 {model} 已在本地缓存中",
            }, elapsed)

        # 后台异步下载（to_thread + 去重），请求立即返回，不再 join 阻塞事件循环
        started = _asr_start_download(
            model, lambda: preload_model(model, models_dir=models_dir)
        )
        elapsed = time.time() - t0
        if not started:
            return format_summary({
                "model": model,
                "cached": False,
                "downloaded": False,
                "message": f"模型 {model} 已在后台下载中，请稍后重试",
            }, elapsed)
        return format_summary({
            "model": model,
            "cached": False,
            "downloaded": False,
            "message": f"模型 {model} 后台下载已启动，完成后可再次调用本接口确认",
        }, elapsed)
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="asr-download-model")


# coding=utf-8
"""音频转写路由：本地转写任务、采集转写工作流与文稿导出。"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal, Optional, Union

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from utils.auth import require_auth
from utils.error_handling import safe_http_error
from utils.output_dir import (
    output_sandbox_enabled as _output_sandbox_enabled,
    resolve_output_dir as _secure_resolve_output_dir,
)

from api.common import (
    api_profile_http_error as _api_profile_http_error,
    api_profile_service as _api_profile_service,
    content_disposition,
    format_summary,
    require_local_picker_client,
)
from api.runtime import (
    ensure_transcribe_store,
    ensure_transcribe_worker,
    ensure_workflow_store,
    ensure_workflow_worker,
)

router = APIRouter()

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _transcribe_export_filename(task, fmt: str) -> str:
    """给用户下载的文稿一个可读名，内部文件仍保持 transcript.<fmt>。"""
    from pathlib import Path
    from utils.filename_safety import safe_component

    source = task.source if isinstance(task.source, dict) else {}
    display = str(source.get("display_name") or task.task_id)
    media_suffixes = {".mp4", ".mkv", ".mov", ".webm", ".flv", ".m4v", ".ts", ".avi", ".wmv",
                      ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr"}
    if Path(display).suffix.lower() in media_suffixes:
        display = Path(display).stem
    stem = safe_component(display, fallback="转写文稿", max_length=80)
    short_id = re.sub(r"[^A-Za-z0-9]", "", str(task.task_id))[-8:] or "task"
    return f"{stem}_{short_id}.{fmt}"


from services.transcribe.models import TranscribeError  # noqa: E402
from services.transcribe.workflow_models import TranscribeWorkflow, WorkflowStatus  # noqa: E402
from services.transcribe.workflow_store import WorkflowError  # noqa: E402
from services.transcribe.limits import (  # noqa: E402
    CLOUD_ENGINES,
    MediaTooLongError,
    cloud_duration_limit_message,
    exceeds_cloud_duration_limit,
)

# TranscribeError.code → HTTP 状态码映射（V2 §12.2）
_TRANSCRIBE_ERROR_HTTP = {
    "invalid_media": 400,
    "source_not_found": 404,
    "task_not_terminal": 409,
    "invalid_state_transition": 409,
    "engine_not_ready": 422,
    "extractor_not_ready": 422,
    "invalid_task_id": 422,
    "insufficient_storage": 507,
    "cloud_provider_error": 502,
}


class TranscribeWorkflowCreateRequest(BaseModel):
    source: dict = Field(..., description="single_work 或 user_home 来源")
    download_dir: str = Field("", max_length=500)
    # 默认值由来源决定：单作品为 1，主页采集为 20。
    max_videos: Optional[int] = Field(None, ge=0, le=2000)
    video_quality: Literal["auto", "highest", "1080p", "720p", "540p", "lowest"] = "auto"
    failure_policy: Literal["continue", "stop"] = "continue"
    auto_transcribe: bool = True
    engine: str = Field("auto", max_length=40)
    api_profile_id: str | None = Field(None, max_length=100)
    api_model_id: str | None = Field(None, max_length=200)
    whisper_model: str | None = Field(None, max_length=40)
    retain_audio: bool = False
    max_cloud_files: int = Field(0, ge=0, le=2000)
    max_estimated_cost: float | None = Field(None, ge=0, le=1_000_000)
    estimated_cost_per_minute: float = Field(0, ge=0, le=1_000_000)
    cloud_privacy_confirmed: bool = False


def _workflow_error_response(exc: Exception) -> HTTPException:
    code = getattr(exc, "code", "workflow_error")
    status = {
        "workflow_queue_full": 503,
        "workflow_running": 409,
        "workflow_not_resumable": 409,
        "workflow_resume_invalid": 409,
        "workflow_not_found": 404,
        "invalid_workflow_transition": 409,
        "invalid_download_dir": 422,
        "invalid_source": 422,
        "profile_in_use": 409,
    }.get(code, 500)
    message = str(exc) if code != "workflow_error" else "工作流操作失败"
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _workflow_resolve_model(req: TranscribeWorkflowCreateRequest) -> dict:
    """校验并冻结工作流模型快照；不保存任何凭证内容。"""
    engine = req.engine
    if engine not in {"auto", "sherpa", "whisper", "qwen_audio_flash", "mimo_asr"}:
        raise HTTPException(status_code=422, detail={"code": "model_unavailable", "message": "不支持的识别引擎"})
    if engine in {"qwen_audio_flash", "mimo_asr"} and not req.cloud_privacy_confirmed:
        raise HTTPException(status_code=422, detail={"code": "cloud_privacy_required", "message": "云模型必须确认音频上传和计费"})
    from services.transcribe.engine_factory import get_engine_capabilities
    caps = get_engine_capabilities()
    engines = caps.get("engines", {}) if isinstance(caps, dict) else {}
    if engine == "auto":
        recommended = caps.get("recommended_engine") if isinstance(caps, dict) else None
        if not recommended:
            raise HTTPException(status_code=422, detail={"code": "model_unavailable", "message": "没有可用的本地识别引擎"})
        # ``auto`` is a creation-time convenience, not a runtime policy:
        # persist the selected local engine so every child uses the same one.
        engine = str(recommended)
    if engine == "whisper":
        # Capability probes the default model only. Check the actual model
        # chosen by this workflow to prevent a later implicit multi-GB fetch.
        _require_transcribe_whisper_model_cached(req)
    elif engine == "sherpa" and not (engines.get("sherpa") or {}).get("ready"):
        raise HTTPException(status_code=422, detail={"code": "model_unavailable", "message": (engines.get("sherpa") or {}).get("reason") or "本地模型未就绪"})

    snapshot = {"engine": engine, "whisper_model": req.whisper_model or "", "capabilities_ready": True}
    profile_name = "本地模型"
    model_display_name = engine
    if engine == "qwen_audio_flash":
        if not req.api_profile_id:
            raise HTTPException(status_code=422, detail={"code": "model_unavailable", "message": "请选择云端 API Profile"})
        try:
            from services.api_profiles import get_api_profile_service
            profile, model = get_api_profile_service().resolve("transcribe_cloud", req.api_profile_id, req.api_model_id or "")
            if profile.protocol != "qwen_audio_sse":
                raise ValueError("音频转写仅支持 qwen_audio_sse 协议")
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"code": "model_unavailable", "message": str(exc)}) from exc
        profile_name, model_display_name = profile.name, model.label or model.model_id
        snapshot.update({"api_profile_id": profile.profile_id, "api_model_id": model.model_id, "profile_name": profile_name, "model_display_name": model_display_name})
    elif engine == "mimo_asr":
        try:
            info = engines.get("mimo") or {}
            if not info.get("ready"):
                raise ValueError(info.get("reason") or "MiMo 预设未就绪")
            from services.api_profiles import get_api_profile_service
            service = get_api_profile_service()
            profile = service.find_preset_profile("mimo_asr")
            if profile is None:
                raise ValueError("MiMo 预设未配置")
            profile, model = service.resolve("transcribe_cloud", profile.profile_id, req.api_model_id or "")
            if profile.preset_id != "mimo_asr" or profile.protocol != "chat_completions":
                raise ValueError("MiMo 转写仅支持已安装的预设配置")
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"code": "model_unavailable", "message": str(exc)}) from exc
        profile_name, model_display_name = profile.name, model.label or model.model_id
        snapshot.update({"api_profile_id": profile.profile_id, "api_model_id": model.model_id, "profile_name": profile_name, "model_display_name": model_display_name})
    else:
        snapshot.update({"profile_name": profile_name, "model_display_name": model_display_name})
    return {"engine": engine, "profile_name": profile_name, "model_display_name": model_display_name, "profile_id": snapshot.get("api_profile_id", ""), "model_id": snapshot.get("api_model_id", ""), "snapshot": snapshot}


def _workflow_download_dir(raw: str) -> str:
    try:
        resolved = _secure_resolve_output_dir(raw or "", "Downloads/transcribe-workflow", sandbox=_output_sandbox_enabled())
        path = Path(resolved).resolve()
        # 放宽输出沙箱时仍不能把整块磁盘、项目根或私有凭证目录作为
        # 工作流下载根；媒体目录后续会由 adapter 自动创建在此根下。
        if path == Path(path.anchor) or path == PROJECT_ROOT.resolve():
            raise ValueError("unsafe workflow download directory")
        from utils.app_paths import get_runtime_root
        private_roots = [
            get_runtime_root() / "datas" / "secrets",
            get_runtime_root() / "datas" / "cookie",
            PROJECT_ROOT / "datas" / "secrets",
            PROJECT_ROOT / "datas" / "cookie",
        ]
        protected_roots = [
            Path(os.environ.get("WINDIR", "C:/Windows")),
            Path(os.environ.get("ProgramFiles", "C:/Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
        ]
        for protected_root in protected_roots:
            try:
                path.relative_to(protected_root.resolve())
            except (ValueError, OSError):
                continue
            raise ValueError("workflow download directory is protected system storage")
        for private_root in private_roots:
            try:
                path.relative_to(private_root.resolve())
            except ValueError:
                continue
            raise ValueError("workflow download directory is private storage")
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".workflow-write-{uuid.uuid4().hex}.tmp"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return str(path)
    except HTTPException:
        raise
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_download_dir", "message": "下载目录不可写或不安全"}) from exc


@router.post("/transcribe/workflows/pick-download-dir")
async def api_pick_transcribe_workflow_dir(request: Request, _auth: bool = Depends(require_auth)):
    # The native directory picker operates on the server desktop and returns
    # an absolute server-side path. Do not expose that path to remote clients,
    # even when they hold a valid API key.
    require_local_picker_client(request)
    from utils.download_settings import get_download_dir_for_display, pick_download_dir
    try:
        chosen = await asyncio.to_thread(pick_download_dir)
    except Exception:
        raise HTTPException(status_code=409, detail={"code": "directory_picker_unavailable", "message": "当前环境无法打开系统文件夹选择器"})
    if not chosen:
        current_dir = get_download_dir_for_display()
        return format_summary({"cancelled": True, "download_dir": current_dir, "writable": bool(current_dir)}, 0)
    try:
        # Use the exact same sandbox and private-directory policy as creation
        # so a directory chosen here cannot fail later for a hidden reason.
        path = _workflow_download_dir(str(chosen))
    except HTTPException:
        raise
    return format_summary({"cancelled": False, "download_dir": path, "writable": True}, 0)


@router.post("/transcribe/workflows")
async def api_create_transcribe_workflow(req: TranscribeWorkflowCreateRequest, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        if not req.auto_transcribe:
            raise HTTPException(status_code=422, detail={"code": "auto_transcribe_required", "message": "本工作流必须自动进入转写"})
        source_type = str(req.source.get("type") or "")
        source_url = str(req.source.get("url") or "").strip()
        if source_type not in {"single_work", "user_home"} or not source_url:
            raise HTTPException(status_code=422, detail={"code": "invalid_source", "message": "来源类型或链接无效"})
        try:
            from services.collect.bridge import CurrentBridge

            normalized_source = await asyncio.to_thread(CurrentBridge.normalize_target, source_url)
            expected_target = "work" if source_type == "single_work" else "user"
            if normalized_source.get("target_type") != expected_target:
                raise ValueError("链接类型与采集方式不匹配")
            source_url = str(normalized_source.get("source_target") or source_url)
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_source", "message": "作品或主页链接无效"}) from exc
        max_videos = req.max_videos if req.max_videos is not None else (1 if source_type == "single_work" else 20)
        if source_type == "single_work" and max_videos not in {0, 1}:
            raise HTTPException(status_code=422, detail={"code": "invalid_source", "message": "单作品工作流 max_videos 必须为 1"})
        download_dir = _workflow_download_dir(req.download_dir)
        model = _workflow_resolve_model(req)
        if model["engine"] in {"qwen_audio_flash", "mimo_asr"} and req.max_estimated_cost is not None and req.estimated_cost_per_minute <= 0:
            raise HTTPException(status_code=422, detail={"code": "cloud_cost_rate_required", "message": "设置预计费用上限时需要填写每分钟预估费用"})
        if model["engine"] in {"qwen_audio_flash", "mimo_asr"}:
            model["snapshot"]["estimated_cost_per_minute"] = req.estimated_cost_per_minute
        workflow_id = "w_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:12]
        workflow = TranscribeWorkflow(
            workflow_id=workflow_id, source_type=source_type, source_url=source_url,
            download_dir=download_dir, max_videos=1 if source_type == "single_work" else max_videos,
            video_quality=req.video_quality, failure_policy=req.failure_policy, retain_audio=req.retain_audio,
            requested_engine=model["engine"], api_profile_id=model["profile_id"], api_model_id=model["model_id"],
            api_profile_name=model["profile_name"], api_model_display_name=model["model_display_name"],
            whisper_model=req.whisper_model, model_snapshot=model["snapshot"],
            max_cloud_files=req.max_cloud_files if model["engine"] in {"qwen_audio_flash", "mimo_asr"} else 0,
            max_estimated_cost=req.max_estimated_cost if model["engine"] in {"qwen_audio_flash", "mimo_asr"} else None,
            checkpoint={"phase": "pending", "next_item_id": ""},
        )
        ensure_workflow_store().create_workflow(workflow)
        if not ensure_workflow_worker().submit(workflow_id):
            ensure_workflow_store().transition(workflow_id, WorkflowStatus.FAILED.value, error={"code": "workflow_queue_full", "message": "工作流队列已满"})
            raise HTTPException(status_code=503, detail={"code": "workflow_queue_full", "message": "工作流队列已满，请稍后重试"})
        return format_summary({"workflow_id": workflow_id, "status": workflow.status}, time.time() - t0)
    except HTTPException:
        raise
    except (WorkflowError, ValueError) as exc:
        raise _workflow_error_response(exc)
    except Exception as exc:
        raise safe_http_error(exc, context="transcribe-workflow-create")


@router.get("/transcribe/workflows")
async def api_list_transcribe_workflows(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), _auth: bool = Depends(require_auth)):
    return format_summary(ensure_workflow_store().list_workflows(limit=limit, offset=offset), 0)


@router.get("/transcribe/workflows/{workflow_id}")
async def api_transcribe_workflow_detail(workflow_id: str, _auth: bool = Depends(require_auth)):
    workflow = ensure_workflow_store().get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail={"code": "workflow_not_found", "message": "工作流不存在"})
    return format_summary(workflow.public_dict(), 0)


@router.get("/transcribe/workflows/{workflow_id}/items")
async def api_transcribe_workflow_items(workflow_id: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), _auth: bool = Depends(require_auth)):
    store = ensure_workflow_store()
    if store.get_workflow(workflow_id) is None:
        raise HTTPException(status_code=404, detail={"code": "workflow_not_found", "message": "工作流不存在"})
    items = await asyncio.to_thread(store.get_manifest_items, workflow_id, public=True)
    return format_summary({"items": items[offset:offset + limit], "total": len(items)}, 0)


@router.post("/transcribe/workflows/{workflow_id}/cancel")
async def api_cancel_transcribe_workflow(workflow_id: str, _auth: bool = Depends(require_auth)):
    try:
        if ensure_workflow_store().get_workflow(workflow_id) is None:
            raise HTTPException(status_code=404, detail={"code": "workflow_not_found", "message": "工作流不存在"})
        requested = ensure_workflow_worker().cancel(workflow_id)
        if not requested:
            raise HTTPException(status_code=409, detail={"code": "invalid_workflow_transition", "message": "工作流当前不可取消"})
        workflow = ensure_workflow_store().get_workflow(workflow_id)
        return format_summary({"cancel_requested": True, "status": workflow.status if workflow else None}, 0)
    except HTTPException:
        raise
    except Exception as exc:
        raise _workflow_error_response(exc)


@router.post("/transcribe/workflows/{workflow_id}/resume")
async def api_resume_transcribe_workflow(workflow_id: str, _auth: bool = Depends(require_auth)):
    try:
        # resume → runner.validate_resume 会对每个已下载条目同步 ffprobe（单个最长 30 s），
        # 放到线程池执行以免阻塞事件循环；KeyError / WorkflowError 经 await 原样抛出，下方 except 不变
        worker = ensure_workflow_worker()
        if not await asyncio.to_thread(worker.resume, workflow_id):
            raise WorkflowError("工作流队列已满", code="workflow_queue_full")
        workflow = ensure_workflow_store().get_workflow(workflow_id)
        return format_summary({"workflow_id": workflow_id, "status": workflow.status if workflow else None}, 0)
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "workflow_not_found", "message": "工作流不存在"})
    except Exception as exc:
        raise _workflow_error_response(exc)


@router.post("/transcribe/workflows/{workflow_id}/abandon")
async def api_abandon_transcribe_workflow(workflow_id: str, _auth: bool = Depends(require_auth)):
    try:
        workflow = ensure_workflow_worker().abandon(workflow_id, "user abandoned")
        return format_summary({"workflow_id": workflow_id, "status": workflow.status}, 0)
    except KeyError:
        raise HTTPException(status_code=404, detail={"code": "workflow_not_found", "message": "工作流不存在"})
    except Exception as exc:
        raise _workflow_error_response(exc)


@router.post("/transcribe/workflows/{workflow_id}/retry-failed")
async def api_retry_transcribe_workflow(workflow_id: str, _auth: bool = Depends(require_auth)):
    try:
        # retry_failed 逐条目重写整份清单文件（同步 IO），放到线程池执行
        worker = ensure_workflow_worker()
        changed = await asyncio.to_thread(worker.retry_failed, workflow_id)
        if not changed:
            raise HTTPException(status_code=409, detail={"code": "workflow_not_resumable", "message": "没有可重试的失败项"})
        workflow = ensure_workflow_store().get_workflow(workflow_id)
        return format_summary({"workflow_id": workflow_id, "status": workflow.status}, 0)
    except HTTPException:
        raise
    except Exception as exc:
        raise _workflow_error_response(exc)


@router.delete("/transcribe/workflows/{workflow_id}")
async def api_delete_transcribe_workflow(workflow_id: str, _auth: bool = Depends(require_auth)):
    try:
        store = ensure_workflow_store()
        if store.get_workflow(workflow_id) is None:
            raise HTTPException(status_code=404, detail={"code": "workflow_not_found", "message": "工作流不存在"})
        # delete_workflow 会递归删除整个媒体目录，放到线程池避免阻塞事件循环。
        await asyncio.to_thread(store.delete_workflow, workflow_id)
        return format_summary({"deleted": True, "workflow_id": workflow_id}, 0)
    except HTTPException:
        raise
    except Exception as exc:
        raise _workflow_error_response(exc)

# 不允许再次发起取消的状态：终态 + 已在取消中
_TRANSCRIBE_UNCANCELLABLE_STATUSES = frozenset({
    "done", "failed", "cancelled", "interrupted", "cancelling",
})


def _transcribe_error_response(exc: TranscribeError) -> HTTPException:
    """将转写异常映射为携带稳定错误码的 HTTPException（detail 为对象）。"""
    status = _TRANSCRIBE_ERROR_HTTP.get(getattr(exc, "code", ""), 500)
    return HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)})


def _require_transcribe_whisper_model_cached(req: "TranscribeCreateRequest") -> None:
    """创建前校验 whisper 目标模型已缓存（按请求指定模型，而非默认模型）。"""
    from services.asr.config import ASRConfig
    from services.asr.local_whisper import effective_whisper_model, is_model_cached

    cfg = ASRConfig.from_env()
    # 与实际加载选型统一（含 CUDA 自动升档 large-v3），避免校验通过后运行期静默下载
    target_model = effective_whisper_model(cfg, requested_model=req.whisper_model)
    if not is_model_cached(target_model, cfg.models_dir):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "engine_not_ready",
                "message": f"whisper 模型 {target_model} 未缓存，请先到「模型下载」页预下载后再创建任务。",
            },
        )


class _TranscribeSourceDownloaded(BaseModel):
    type: Literal["downloaded"]
    ref: str = Field(..., min_length=1, max_length=200, description="下载记录稳定引用 sec_uid:aweme_id")


def _transcribe_allowed_datas_roots() -> list[Path]:
    """转写 path 源允许的根目录：项目 datas/ 与运行时根 datas/。"""
    from utils.app_paths import get_runtime_root

    roots = [PROJECT_ROOT / "datas", get_runtime_root() / "datas"]
    return [Path(r).resolve() for r in roots]


class _TranscribeSourcePath(BaseModel):
    type: Literal["path"]
    path: str = Field(..., min_length=1, max_length=1000, description="本地媒体文件绝对路径")

    @field_validator("path")
    @classmethod
    def _check_subtree(cls, value: str) -> str:
        """path 源必须是绝对路径；沙箱开启时限制在 datas/ 子树内，防任意文件读取/路径穿越。

        与输出目录沙箱联动：DOUYIN_GET_OUTPUT_DIR_SANDBOX=0/false/no/off 时放宽，
        允许任意本地绝对路径（如 D:\\AIGC下载\\xxx.mp4）。
        """
        # 始终拒绝 UNC 网络路径（防 NTLM 凭据泄露，与输出目录沙箱一致）
        if value.startswith("\\\\") or value.startswith("//"):
            raise HTTPException(status_code=400, detail="转写源路径不支持 UNC 网络路径，请改用本地路径")
        path = Path(value)
        if not path.is_absolute():
            raise HTTPException(status_code=400, detail="转写源路径必须是绝对路径")
        try:
            resolved = path.resolve()
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"转写源路径无法解析: {exc}")
        if not _output_sandbox_enabled():
            # 放宽模式：允许任意本地绝对路径
            return value
        for root in _transcribe_allowed_datas_roots():
            try:
                resolved.relative_to(root)
                return value
            except ValueError:
                continue
        raise HTTPException(
            status_code=400,
            detail="转写源路径必须位于 datas/ 目录下",
        )


_TranscribeSource = Annotated[
    Union[_TranscribeSourceDownloaded, _TranscribeSourcePath],
    Field(discriminator="type"),
]


class TranscribeCreateRequest(BaseModel):
    source: _TranscribeSource
    extractor: str = Field("local", max_length=20)
    action: Literal["transcribe", "extract_only"] = "transcribe"
    """任务动作：transcribe=识别音频（提取+识别+导出）；extract_only=仅分离音频（只提取 WAV）。"""
    engine: str = Field("auto", max_length=40)
    api_profile_id: str | None = Field(None, max_length=100)
    api_model_id: str | None = Field(None, max_length=200)
    whisper_model: str | None = Field(None, max_length=40)
    retain_audio: bool = False
    cloud_privacy_confirmed: bool = False
    """云引擎隐私/计费确认（V2 §15）：选 qwen_audio_flash 时必须为 True。"""
    context_enhance: bool = False
    """是否启用上下文增强（Prompt 上下文：热词/领域描述，仅 qwen-audio 云引擎生效）。"""
    context_text: str = Field("", max_length=2000, description="上下文内容（热词/领域描述）")


class _QwenKeyUpdateRequest(BaseModel):
    api_key: str = Field(..., min_length=1, max_length=300, description="qwen-audio DashScope API Key")


@router.get("/transcribe/capabilities")
async def api_transcribe_capabilities(_auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        from services.transcribe.engine_factory import get_engine_capabilities

        capabilities = get_engine_capabilities()
        capabilities["media_upload_enabled"] = os.environ.get("DOUYIN_GET_DISABLE_MEDIA_UPLOAD", "").lower() not in {"1", "true", "yes", "on"}
        return format_summary(capabilities, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="transcribe-capabilities")


@router.get("/transcribe/qwen-key")
async def api_transcribe_qwen_key_get(_auth: bool = Depends(require_auth)):
    """查询 qwen-audio API Key 是否已配置（只返回布尔，不回显凭证内容，V2 §15）。"""
    t0 = time.time()
    try:
        from services.asr.qwen_api_key import qwen_api_key_configured

        return format_summary({"configured": qwen_api_key_configured()}, time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="transcribe-qwen-key-get")


@router.post("/transcribe/qwen-key")
async def api_transcribe_qwen_key_set(
    req: _QwenKeyUpdateRequest,
    _auth: bool = Depends(require_auth),
):
    """保存 qwen-audio API Key（过渡版）：同步旧密钥文件与迁移用 Profile。

    自配置中心上线后该接口不再作为新页面入口，调用方应迁移到
    ``/api/settings/api-profiles``；响应携带 ``deprecated: true``。
    """
    t0 = time.time()
    try:
        extra = await asyncio.to_thread(_api_profile_service().save_qwen_key_legacy, req.api_key)
        return format_summary(
            {"configured": True, "hot_updated": True, "deprecated": True, **extra},
            time.time() - t0,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail={"code": "invalid_api_key", "message": str(e)})
    except Exception as e:
        raise _api_profile_http_error(e)


async def _write_upload_limited(file, dest: Path, max_bytes: int) -> int:
    written = 0
    try:
        with open(dest, "wb") as fh:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            "code": "upload_too_large",
                            "message": f"上传文件超过大小限制（{max_bytes} 字节）",
                        },
                    )
                fh.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    return written


@router.post("/transcribe/upload-draft")
async def api_transcribe_upload_draft(
    file: UploadFile = File(...),
    _auth: bool = Depends(require_auth),
):
    """拖入文件上传为本地草稿，返回服务器落盘路径。

    浏览器拖放拿不到客户端完整路径，前端把拖入的媒体文件上传到此草稿目录后
    回填「本地文件路径」输入框。草稿位于 ``datas/transcribe/drafts/``（在来源
    沙箱允许的 datas/ 子树内），创建任务时与手动路径走同一套校验。
    """
    t0 = time.time()
    try:
        from douyin_get.core.media_limits import max_upload_bytes
        from services.transcribe.source_resolver import _ALLOWED_EXTENSIONS
        from utils.app_paths import get_runtime_root

        original_name = (file.filename or "").strip()
        suffix = Path(original_name).suffix.lower()
        if suffix not in _ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "unsupported_media",
                    "message": f"不支持的媒体格式: {suffix or '未知'}，仅支持视频/音频扩展名",
                },
            )

        drafts_dir = get_runtime_root() / "datas" / "transcribe" / "drafts"
        drafts_dir.mkdir(parents=True, exist_ok=True)
        # 顺带清理 24 小时前的草稿，避免拖入后未建任务导致目录膨胀
        cutoff = time.time() - 24 * 3600
        for old in drafts_dir.glob("draft_*"):
            try:
                if old.is_file() and old.stat().st_mtime < cutoff:
                    old.unlink(missing_ok=True)
            except OSError:
                pass

        dest = drafts_dir / f"draft_{uuid.uuid4().hex[:16]}{suffix}"
        await _write_upload_limited(file, dest, max_upload_bytes())
        return format_summary(
            {"path": str(dest.resolve()), "name": dest.name, "size": dest.stat().st_size},
            time.time() - t0,
        )
    except Exception as e:
        raise safe_http_error(e, context="transcribe-upload-draft")


@router.post("/transcribe/tasks")
async def api_transcribe_create(
    req: TranscribeCreateRequest,
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        import uuid as _uuid

        from services.transcribe.models import TranscribeTask
        from services.transcribe.source_resolver import resolve_source
        from services.transcribe.engine_factory import get_engine_capabilities

        # M1 仅本地提取；云媒体提取未实现前显式拒绝
        if req.extractor != "local":
            raise HTTPException(
                status_code=422,
                detail={"code": "extractor_not_ready", "message": "云媒体提取尚未实现，请使用本地 ffmpeg。"},
            )

        # engine="local" 是历史命名，API 层统一映射为 "whisper" 后再预检
        engine = "whisper" if req.engine == "local" else req.engine

        # 仅分离音频任务不需要识别引擎，跳过引擎预检
        if req.action != "extract_only":
            # 创建前轻量校验引擎可用性（避免排队后才暴露缺失）
            caps = get_engine_capabilities()
            if engine == "auto":
                if not caps.get("recommended_engine"):
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "engine_not_ready", "message": "无可用本地转写引擎，请先下载模型。"},
                    )
                if caps.get("recommended_engine") == "whisper":
                    _require_transcribe_whisper_model_cached(req)
            elif engine == "whisper":
                # 按请求指定的 whisper_model（而非默认模型）校验缓存
                _require_transcribe_whisper_model_cached(req)
            elif engine == "qwen_audio_flash":
                # 云隐私/计费确认（V2 §15）：必须显式勾选，避免意外产生云费用
                if not req.cloud_privacy_confirmed:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "cloud_privacy_required",
                            "message": "请先勾选「音频将上传至第三方云服务并可能产生费用」确认后再创建任务。",
                        },
                    )
                if req.api_profile_id:
                    try:
                        profile, selected_model = _api_profile_service().resolve(
                            "transcribe_cloud", req.api_profile_id, req.api_model_id or ""
                        )
                        if profile.protocol != "qwen_audio_sse":
                            raise ValueError("音频转写仅支持 qwen_audio_sse 协议")
                    except Exception as exc:
                        raise _api_profile_http_error(exc)
                else:
                    _info = (caps.get("engines") or {}).get("qwen")
                    if not _info or not _info.get("ready"):
                        _reason = (_info or {}).get("reason", "qwen-audio API Key 未配置")
                        raise HTTPException(
                            status_code=422,
                            detail={
                                "code": "engine_not_ready",
                                "message": f"转写引擎未就绪：{_reason}（请到“配置 API”添加转写模型）",
                            },
                        )
            elif engine == "mimo_asr":
                # mimo 云引擎：同样要求隐私/计费确认；仅接受 MiMo 预设 Profile
                if not req.cloud_privacy_confirmed:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "cloud_privacy_required",
                            "message": "请先勾选「音频将上传至第三方云服务并可能产生费用」确认后再创建任务。",
                        },
                    )
                _info = (caps.get("engines") or {}).get("mimo")
                if not _info or not _info.get("ready"):
                    _reason = (_info or {}).get("reason", "MiMo 预设未配置")
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "engine_not_ready", "message": f"转写引擎未就绪：{_reason}"},
                    )
                if req.api_profile_id:
                    try:
                        from services.api_profiles.models import ProfileValidationError as _PVE

                        _preset_profile = _api_profile_service().get(req.api_profile_id)
                        if _preset_profile.preset_id != "mimo_asr":
                            raise _PVE("mimo_asr 引擎仅支持 MiMo 预设配置")
                        profile, selected_model = _preset_profile, next(
                            (m for m in _preset_profile.models if m.enabled), None
                        )
                    except Exception as exc:
                        raise _api_profile_http_error(exc)
            else:
                _info = (caps.get("engines") or {}).get(engine)
                if not _info or not _info.get("ready"):
                    _reason = (_info or {}).get("reason", "引擎不可用")
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "engine_not_ready", "message": f"转写引擎未就绪：{_reason}"},
                    )

        # 上下文增强仅 qwen 云引擎支持（Prompt 上下文：热词/领域描述提升专有名词准确率）
        if req.context_enhance and req.action != "extract_only":
            if not req.context_text.strip():
                raise HTTPException(
                    status_code=422,
                    detail={"code": "invalid_context", "message": "启用上下文增强时请填写上下文内容（热词/领域描述）。"},
                )
            if engine != "qwen_audio_flash":
                raise HTTPException(
                    status_code=422,
                    detail={"code": "context_unsupported",
                            "message": "上下文增强仅支持 qwen-audio（云）引擎，本地引擎请关闭该选项。"},
                )

        source_dict = req.source.model_dump()
        # resolve_source 内部同步 ffprobe（最长 30 s），放到线程池执行；
        # SourceNotFoundError / InvalidMediaError 经 await 原样抛出，仍由下方 except TranscribeError 映射
        resolved = await asyncio.to_thread(resolve_source, source_dict)

        # 云引擎成本保护上限（默认 2 小时）：常量与文案由 services/transcribe/limits.py 统一提供；
        # 时长未知时此处放行，runner 会在提取音频后用真实 WAV 时长做第二次校验
        if engine in CLOUD_ENGINES:
            duration = resolved.get("media_duration_sec")
            if exceeds_cloud_duration_limit(engine, duration):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": MediaTooLongError.code,
                        "message": cloud_duration_limit_message(engine, float(duration)),
                    },
                )

        task_id = "t_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + _uuid.uuid4().hex[:12]
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        task = TranscribeTask(
            task_id=task_id,
            source=source_dict,
            resolved_path=resolved["resolved_path"],
            extractor=req.extractor,
            action=req.action,
            requested_engine=req.engine,
            api_profile_id=req.api_profile_id or "",
            api_model_id=req.api_model_id or "",
            api_profile_name=profile.name if engine in ("qwen_audio_flash", "mimo_asr") and req.api_profile_id else "",
            api_model_display_name=selected_model.label if engine in ("qwen_audio_flash", "mimo_asr") and req.api_profile_id and selected_model else "",
            whisper_model=req.whisper_model,
            context_enhance=req.context_enhance,
            context_text=req.context_text.strip() if req.context_enhance else "",
            # 仅分离音频：提取产物即交付物，强制保留
            retain_audio=req.retain_audio or req.action == "extract_only",
            media_duration_sec=resolved.get("media_duration_sec"),
            media_size_bytes=resolved.get("media_size_bytes"),
            created_at=now,
            updated_at=now,
        )
        task.source["display_name"] = resolved.get("display_name", "")

        ensure_transcribe_store().create_task(task)
        ensure_transcribe_worker().submit(task_id)
        return format_summary({"task_id": task_id}, time.time() - t0)
    except HTTPException:
        raise
    except TranscribeError as e:
        raise _transcribe_error_response(e)
    except Exception as e:
        raise safe_http_error(e, context="transcribe-create")


@router.get("/transcribe/tasks")
async def api_transcribe_list(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        return format_summary(ensure_transcribe_store().list_tasks(limit=limit, offset=offset), time.time() - t0)
    except Exception as e:
        raise safe_http_error(e, context="transcribe-list")


@router.get("/transcribe/tasks/{task_id}")
async def api_transcribe_detail(task_id: str, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        task = ensure_transcribe_store().get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        task_dict = task.to_dict()
        # 与列表接口一致：不泄露本地绝对路径（source 字段保留，前端详情展示来源需要）
        task_dict.pop("resolved_path", None)
        return format_summary(task_dict, time.time() - t0)
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="transcribe-detail")


@router.post("/transcribe/tasks/{task_id}/cancel")
async def api_transcribe_cancel(task_id: str, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        task = ensure_transcribe_store().get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        # 终态或已在取消中的任务不允许再次取消，返回 409（detail 含稳定错误码）
        if task.status in _TRANSCRIBE_UNCANCELLABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "invalid_state_transition",
                    "message": f"任务当前状态 {task.status} 无法取消",
                },
            )
        requested = ensure_transcribe_worker().cancel(task_id)
        if not requested:
            raise HTTPException(
                status_code=409,
                detail={"code": "invalid_state_transition", "message": "任务状态已变化，无法取消"},
            )
        task = ensure_transcribe_store().get_task(task_id)
        return format_summary(
            {"cancel_requested": requested, "status": task.status if task else None},
            time.time() - t0,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="transcribe-cancel")


@router.delete("/transcribe/tasks/{task_id}")
async def api_transcribe_delete(task_id: str, _auth: bool = Depends(require_auth)):
    t0 = time.time()
    try:
        if not ensure_transcribe_store().get_task(task_id):
            raise HTTPException(status_code=404, detail="任务不存在")
        ensure_transcribe_store().delete_task(task_id)
        return format_summary({"deleted": True, "task_id": task_id}, time.time() - t0)
    except HTTPException:
        raise
    except TranscribeError as e:
        raise _transcribe_error_response(e)
    except Exception as e:
        raise safe_http_error(e, context="transcribe-delete")


@router.get("/transcribe/tasks/{task_id}/records")
async def api_transcribe_records(
    task_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    _auth: bool = Depends(require_auth),
):
    t0 = time.time()
    try:
        # 任务存在性校验（兼作路径穿越防护：不存在即 404，不拼路径读文件）
        store = ensure_transcribe_store()
        if not store.get_task(task_id):
            raise HTTPException(status_code=404, detail="任务不存在")

        from services.transcribe.records import read_records

        # 统一使用 store.root（而非全局 task_dir），保证测试替身与实例一致；
        # 记录文件读取放到线程池，避免大会话阻塞事件循环。
        records = await asyncio.to_thread(
            read_records, task_id, offset=offset, limit=limit, root=store.root
        )
        return format_summary(records, time.time() - t0)
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="transcribe-records")


@router.get("/transcribe/tasks/{task_id}/export")
async def api_transcribe_export(
    task_id: str,
    fmt: str = Query(..., max_length=10, description="md|csv|srt|txt"),
    _auth: bool = Depends(require_auth),
):
    try:
        if fmt not in ("md", "csv", "srt", "txt"):
            raise HTTPException(status_code=422, detail="不支持的格式，可选 md/csv/srt/txt")
        store = ensure_transcribe_store()
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")

        # 统一使用 store.root（而非全局 task_dir），保证测试替身与实例一致
        file_path = store.root / task_id / f"transcript.{fmt}"
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="文稿不存在")
        media_type = {
            "md": "text/markdown; charset=utf-8",
            "csv": "text/csv; charset=utf-8",
            "srt": "text/plain; charset=utf-8",
            "txt": "text/plain; charset=utf-8",
        }[fmt]
        filename = _transcribe_export_filename(task, fmt)
        return FileResponse(
            file_path,
            filename=filename,
            media_type=media_type,
            headers={"Content-Disposition": content_disposition(filename)},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise safe_http_error(e, context="transcribe-export")


# ——————————————————————————————————————————

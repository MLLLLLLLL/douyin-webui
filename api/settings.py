# coding=utf-8
"""设置路由：下载目录、导出保存与 API Profile / 模型管理。"""

from __future__ import annotations

import asyncio
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from utils.auth import require_auth

from api.common import (
    api_profile_http_error,
    api_profile_service,
    format_summary,
    require_local_picker_client,
)
from api.runtime import ensure_workflow_store as _ensure_workflow_store

router = APIRouter()


class ApiModelRequest(BaseModel):
    model_id: str = Field(..., min_length=1, max_length=200)
    display_name: str = Field("", max_length=200)
    source: Literal["discovered", "custom", "migrated"] = "custom"
    enabled: bool = True
    capabilities: list[str] = Field(default_factory=list, max_length=5)


class ApiProfileRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    provider: str = Field("custom", max_length=40)
    protocol: str = Field("chat_completions", max_length=40)
    base_url: str = Field("", max_length=500)
    models: list[ApiModelRequest] = Field(default_factory=list, max_length=100)
    default_model_id: str = Field("", max_length=200)
    capabilities: list[str] = Field(default_factory=list, max_length=5)
    enabled: bool = True
    timeout_sec: float = Field(45, ge=1, le=600)
    credentials: dict[str, str] = Field(default_factory=dict)


class ApiProfilePatchRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    provider: str | None = Field(None, max_length=40)
    protocol: str | None = Field(None, max_length=40)
    base_url: str | None = Field(None, max_length=500)
    models: list[ApiModelRequest] | None = Field(None, max_length=100)
    default_model_id: str | None = Field(None, max_length=200)
    capabilities: list[str] | None = Field(None, max_length=5)
    enabled: bool | None = None
    timeout_sec: float | None = Field(None, ge=1, le=600)
    credentials: dict[str, str] | None = None


class ApiModelDiscoveryRequest(BaseModel):
    profile_id: str | None = Field(None, max_length=100)
    provider: str = Field("openai_compatible", max_length=40)
    protocol: str = Field("chat_completions", max_length=40)
    base_url: str = Field("", max_length=500)
    credentials: dict[str, str] = Field(default_factory=dict)


class ApiDefaultRequest(BaseModel):
    capability: str = Field(..., max_length=50)
    model_id: str = Field("", max_length=200)


class ApiProfileTestRequest(BaseModel):
    model_id: str = Field("", max_length=200)


class SaveExportRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=128)
    content: str = Field(..., max_length=5_000_000)


# ——————————————————————————————————————————————————————————
# Download settings API
# ——————————————————————————————————————————————————————————

@router.get("/settings/download-dir")
async def api_get_download_dir(_auth: bool = Depends(require_auth)):
    from utils.download_settings import get_download_dir

    return format_summary({"download_dir": get_download_dir()}, 0)


class DownloadDirBody(BaseModel):
    download_dir: str = Field(min_length=1)


@router.post("/settings/download-dir")
async def api_set_download_dir(body: DownloadDirBody, _auth: bool = Depends(require_auth)):
    from utils.download_settings import set_download_dir

    try:
        return format_summary({"download_dir": set_download_dir(body.download_dir)}, 0)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError:
        raise HTTPException(status_code=422, detail="无法保存所选下载目录")


@router.post("/settings/pick-download-dir")
async def api_pick_download_dir(request: Request, _auth: bool = Depends(require_auth)):
    """Open the server-hosted native directory picker without blocking the event loop."""
    require_local_picker_client(request)
    from utils.download_settings import get_download_dir_for_display, pick_download_dir, set_download_dir

    try:
        chosen = await asyncio.to_thread(pick_download_dir)
    except Exception:
        # Headless deployments commonly fail while creating Tk's display.  Do
        # not expose the server exception or leave the caller waiting forever.
        raise HTTPException(status_code=409, detail="当前环境无法打开系统文件夹选择器")

    if not chosen:
        # Cancellation preserves invalid settings without displaying an unsaved fallback.
        current_dir = get_download_dir_for_display()
        return format_summary({"cancelled": True, "download_dir": current_dir}, 0)
    try:
        return format_summary({"cancelled": False, "download_dir": set_download_dir(chosen)}, 0)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError:
        raise HTTPException(status_code=422, detail="无法保存所选下载目录")


@router.post("/settings/save-export")
async def api_save_export(req: SaveExportRequest, _auth: bool = Depends(require_auth)):
    from utils.download_settings import write_export_file

    try:
        saved_path = await asyncio.to_thread(write_export_file, req.filename, req.content)
        return format_summary({"saved_path": str(saved_path)}, 0)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError:
        raise HTTPException(status_code=422, detail="导出文件保存失败")


@router.get("/settings/api-profiles")
async def api_list_api_profiles(_auth: bool = Depends(require_auth)):
    started = time.time()
    try:
        return format_summary(await asyncio.to_thread(api_profile_service().list_profiles), time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


class ApiPresetInstallRequest(BaseModel):
    api_key: str = Field("", max_length=300, description="预设模型的 API Key；MiMo 留空可使用所选端点已保存的 Key")
    connection_id: str = Field("", max_length=40, description="MiMo 计费端点；省略则保留当前端点")


@router.get("/settings/api-profiles/presets")
async def api_list_api_presets(_auth: bool = Depends(require_auth)):
    """列出可用预设及安装状态（不含凭证内容）。"""
    started = time.time()
    try:
        data = await asyncio.to_thread(api_profile_service().list_presets)
        return format_summary({"items": data}, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-profiles/presets/{preset_id}")
async def api_install_api_preset(
    preset_id: str, req: ApiPresetInstallRequest, _auth: bool = Depends(require_auth)
):
    """创建/更新预设；MiMo 允许切换官方计费端点。"""
    started = time.time()
    try:
        data = await asyncio.to_thread(
            api_profile_service().create_from_preset, preset_id, req.api_key, req.connection_id
        )
        return format_summary(data, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-profiles")
async def api_create_api_profile(req: ApiProfileRequest, _auth: bool = Depends(require_auth)):
    started = time.time()
    try:
        payload = req.model_dump()
        credentials = payload.pop("credentials", {})
        payload["models"] = [item.model_dump() for item in req.models]
        data = await asyncio.to_thread(api_profile_service().create, payload, credentials)
        return format_summary(data, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.patch("/settings/api-profiles/{profile_id}")
async def api_update_api_profile(profile_id: str, req: ApiProfilePatchRequest, _auth: bool = Depends(require_auth)):
    started = time.time()
    try:
        payload = req.model_dump(exclude_unset=True)
        credentials = payload.pop("credentials", None)
        if "models" in payload and payload["models"] is not None:
            payload["models"] = [item.model_dump() for item in req.models or []]
        data = await asyncio.to_thread(api_profile_service().update, profile_id, payload, credentials)
        return format_summary(data, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.delete("/settings/api-profiles/{profile_id}")
async def api_delete_api_profile(profile_id: str, _auth: bool = Depends(require_auth)):
    try:
        if _ensure_workflow_store().profile_ref_count(profile_id) > 0:
            raise HTTPException(status_code=409, detail={"code": "profile_in_use", "message": "该 Profile 正被采集转写工作流使用"})
        await asyncio.to_thread(api_profile_service().delete, profile_id)
        return format_summary({"deleted": True, "profile_id": profile_id}, 0)
    except HTTPException:
        raise
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-models/discover")
async def api_discover_api_models(req: ApiModelDiscoveryRequest, _auth: bool = Depends(require_auth)):
    started = time.time()
    try:
        data = await asyncio.to_thread(api_profile_service().discover, req.model_dump())
        return format_summary({"models": data, "persisted": False}, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-profiles/{profile_id}/models/discover")
async def api_refresh_api_models(profile_id: str, _auth: bool = Depends(require_auth)):
    started = time.time()
    try:
        data = await asyncio.to_thread(api_profile_service().discover, {"profile_id": profile_id})
        return format_summary({"models": data, "persisted": False}, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-profiles/{profile_id}/models")
async def api_add_api_model(profile_id: str, req: ApiModelRequest, _auth: bool = Depends(require_auth)):
    try:
        data = await asyncio.to_thread(api_profile_service().add_model, profile_id, req.model_dump())
        return format_summary(data, 0)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.patch("/settings/api-profiles/{profile_id}/models/{model_id:path}")
async def api_update_api_model(profile_id: str, model_id: str, req: ApiModelRequest, _auth: bool = Depends(require_auth)):
    try:
        data = await asyncio.to_thread(api_profile_service().update_model, profile_id, model_id, req.model_dump())
        return format_summary(data, 0)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.delete("/settings/api-profiles/{profile_id}/models/{model_id:path}")
async def api_delete_api_model(profile_id: str, model_id: str, _auth: bool = Depends(require_auth)):
    try:
        data = await asyncio.to_thread(api_profile_service().delete_model, profile_id, model_id)
        return format_summary(data, 0)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-profiles/{profile_id}/default")
async def api_set_api_profile_default(profile_id: str, req: ApiDefaultRequest, _auth: bool = Depends(require_auth)):
    try:
        await asyncio.to_thread(api_profile_service().set_default, profile_id, req.capability, req.model_id)
        return format_summary({"profile_id": profile_id, "capability": req.capability, "model_id": req.model_id}, 0)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.post("/settings/api-profiles/{profile_id}/test")
async def api_test_api_profile(
    profile_id: str,
    req: ApiProfileTestRequest,
    _auth: bool = Depends(require_auth),
):
    started = time.time()
    try:
        data = await asyncio.to_thread(api_profile_service().test, profile_id, req.model_id)
        return format_summary(data, time.time() - started)
    except Exception as exc:
        raise api_profile_http_error(exc)


@router.get("/settings/model-options")
async def api_model_options(capability: str = Query(..., max_length=50), _auth: bool = Depends(require_auth)):
    try:
        return format_summary({"items": await asyncio.to_thread(api_profile_service().model_options, capability)}, 0)
    except Exception as exc:
        raise api_profile_http_error(exc)

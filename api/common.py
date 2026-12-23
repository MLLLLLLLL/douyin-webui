# coding=utf-8
"""路由层共享的响应封装与跨域校验。"""

from __future__ import annotations

import logging
import re
import uuid
from urllib.parse import quote

from fastapi import HTTPException, Request

_logger = logging.getLogger("web_server.errors")

_LOCAL_PICKER_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

# 已知的校验类错误码：消息面向用户（如 URL 格式提示），可安全回显；
# 其余异常（上游代理/网络/内部错误）的原始信息只写服务端日志，客户端仅回固定文案
_KNOWN_API_PROFILE_CLIENT_CODES = frozenset({"invalid_base_url", "missing_credentials", "discovery_unsupported"})


def format_summary(result: dict | list, elapsed: float) -> dict:
    """统一 API 成功响应结构。"""
    return {
        "success": True,
        "elapsed_sec": round(elapsed, 2),
        "data": result,
    }


def resolve_output_dir(output_dir: str = "", default_sub: str = "") -> str:
    """按当前沙箱开关解析用户输出目录。"""
    from utils.output_dir import output_sandbox_enabled, resolve_output_dir as _resolve

    return _resolve(output_dir, default_sub, sandbox=output_sandbox_enabled())


def content_disposition(filename: str) -> str:
    """Build Content-Disposition with ASCII fallback + RFC 5987 filename*."""
    raw = (filename or "download").replace('"', "").replace("\r", "").replace("\n", "")
    ascii_name = re.sub(r"[^\x20-\x7e]", "_", raw) or "download"
    encoded = quote(raw, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


def require_local_picker_client(request: Request) -> None:
    """原生目录选择器运行在服务端桌面，不能开放给远程客户端。"""
    client_host = (request.client.host if request.client else "").lower()
    if client_host not in _LOCAL_PICKER_HOSTS:
        raise HTTPException(
            status_code=403,
            detail={"code": "local_picker_only", "message": "下载目录选择仅支持本机界面"},
        )


def api_profile_service():
    """获取 API Profile 服务单例（延迟导入，避免模块加载期触碰存储）。"""
    from services.api_profiles import get_api_profile_service

    return get_api_profile_service()


def api_profile_http_error(exc: Exception) -> HTTPException:
    """把 API Profile 异常转成 HTTP 错误，未知异常不回显内部细节。"""
    from services.api_profiles.models import ProfileValidationError

    if isinstance(exc, ProfileValidationError):
        return HTTPException(status_code=422, detail={"code": "invalid_api_profile", "message": str(exc)})
    code = getattr(exc, "code", "api_profile_error")
    if code in _KNOWN_API_PROFILE_CLIENT_CODES:
        return HTTPException(status_code=422, detail={"code": code, "message": str(exc)})
    # 未知异常：完整信息（可能含绝对路径/代理地址/上游 URL）只写服务端日志，
    # 客户端统一返回固定文案，避免回显内部细节
    request_id = uuid.uuid4().hex[:12]
    _logger.error(
        "[%s] [api-profile] %s: %s",
        request_id, type(exc).__name__, exc,
        exc_info=True,
    )
    return HTTPException(
        status_code=502,
        detail={"code": "api_profile_internal_error", "message": f"内部错误 (ref: {request_id})"},
    )

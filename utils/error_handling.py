# coding=utf-8
"""
安全错误响应工具。

目标：不将原始异常信息（本地路径、堆栈、内部细节）直接返回给客户端。
改为返回 request ID + 通用错误消息，同时将完整错误记录到服务端日志。
"""

from __future__ import annotations

import logging
import uuid

from fastapi import HTTPException
from fastapi import status as http_status

_logger = logging.getLogger("web_server.errors")


def _new_request_id() -> str:
    return uuid.uuid4().hex[:12]


def safe_http_error(
    exc: Exception,
    *,
    status_code: int = http_status.HTTP_500_INTERNAL_SERVER_ERROR,
    context: str = "",
    log_level: int = logging.ERROR,
) -> HTTPException:
    """记录完整异常，返回仅含 request ID 的 HTTPException。

    若异常本身是 HTTPException（如 422 路径校验失败），直接透传，
    不包装为 500，保留原始状态码和消息。

    Args:
        exc: 原始异常。
        status_code: HTTP 状态码，默认 500。
        context: 可选上下文标识（如函数名）。
        log_level: 日志级别。
    """
    # HTTPException 直接透传，保留原始状态码和消息
    if isinstance(exc, HTTPException):
        if exc.status_code >= 500:
            request_id = _new_request_id()
            ctx = f" [{context}]" if context else ""
            _logger.log(
                log_level,
                "[%s]%s %s: %s",
                request_id, ctx,
                type(exc).__name__, exc.detail,
                exc_info=True,
            )
        return exc

    request_id = _new_request_id()
    ctx = f" [{context}]" if context else ""
    _logger.log(
        log_level,
        "[%s]%s %s: %s",
        request_id,
        ctx,
        type(exc).__name__,
        exc,
        exc_info=True,
    )
    return HTTPException(
        status_code=status_code,
        detail=f"Internal server error (ref: {request_id})",
    )


def safe_client_error(
    exc: Exception,
    *,
    public_message: str,
    status_code: int = http_status.HTTP_400_BAD_REQUEST,
    context: str = "",
) -> HTTPException:
    """业务/客户端错误：对外固定文案，完整异常只写服务端日志。"""
    request_id = _new_request_id()
    ctx = f" [{context}]" if context else ""
    _logger.warning(
        "[%s]%s %s: %s",
        request_id,
        ctx,
        type(exc).__name__,
        exc,
    )
    return HTTPException(
        status_code=status_code,
        detail=public_message,
    )



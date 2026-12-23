# coding=utf-8
"""Cookie 管理路由：查看状态、导入、浏览器登录与刷新。"""

from __future__ import annotations

import asyncio
import json
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Request

from utils.auth import require_auth
from utils.error_handling import safe_http_error

from api.common import format_summary

router = APIRouter()


@router.get("/cookie/list")
async def api_cookie_list(_auth: bool = Depends(require_auth)):
    try:
        from cookie.get_douyin_cookie import browser_login_unavailable_reason, get_cookie_info
        info = get_cookie_info()
        reason = browser_login_unavailable_reason()
        info.update(browser_login_available=not reason, browser_login_message=reason)
        return format_summary(info, 0)
    except Exception as e:
        raise safe_http_error(e, context="cookie-list")


@router.post("/cookie/import")
async def api_cookie_import(request: Request, _auth: bool = Depends(require_auth)):
    # 手动校验敏感请求，避免默认校验响应回显 Cookie 输入。
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 131072:
            raise HTTPException(413, "Cookie 内容过大，请仅粘贴请求头中的 Cookie 值")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "请提交有效的 Cookie 数据") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "请提交有效的 Cookie 数据")
    values = {}
    for key, label in (("dy_cookies", "主站"), ("dy_live_cookies", "直播站")):
        raw = payload.get(key, "")
        if not isinstance(raw, str) or len(raw) > 32768:
            raise HTTPException(400, f"{label} Cookie 必须是文本且不超过 32768 个字符")
        # 仅接受单行 HTTP Cookie 请求头，阻止换行注入 .env / 请求头。
        if any(ord(char) < 32 or ord(char) > 126 for char in raw):
            raise HTTPException(400, f"{label} Cookie 不能含换行或非 ASCII 字符")
        raw = re.sub(r"^cookie\s*:\s*", "", raw.strip(), flags=re.I)
        pairs = []
        for part in raw.split(";"):
            if not part.strip():
                continue
            name, sep, value = part.strip().partition("=")
            if (not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                    or not re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*", value)):
                raise HTTPException(400, f"{label} Cookie 格式错误，请使用 name=value; name2=value2")
            pairs.append(f"{name}={value}")
        values[key] = "; ".join(pairs)
    if not any(values.values()):
        raise HTTPException(400, "请至少填写主站或直播站 Cookie")
    try:
        from cookie.get_douyin_cookie import persist_cookie_env
        from douyin_get.core.config import load_runtime_config
        cfg = load_runtime_config()
        await asyncio.to_thread(
            persist_cookie_env,
            values["dy_cookies"] or cfg.dy_cookies,
            values["dy_live_cookies"] or cfg.dy_live_cookies,
        )
        return format_summary({"status": "imported"}, 0)
    except Exception as e:
        raise safe_http_error(e, context="cookie-import")


@router.post("/cookie/refresh")
async def api_cookie_refresh(_auth: bool = Depends(require_auth)):
    """通过浏览器重新捕获 Cookie（不改变状态语义，仅刷新）。"""
    return await _capture_cookies_endpoint("cookie-refresh", "updated")


@router.post("/cookie/login")
async def api_cookie_login(_auth: bool = Depends(require_auth)):
    """打开浏览器让用户手动登录抖音，捕获并保存 Cookie。"""
    return await _capture_cookies_endpoint("cookie-login", "logged_in")


async def _capture_cookies_endpoint(context: str, status_label: str):
    t0 = time.time()
    from cookie.get_douyin_cookie import CookieBrowserUnavailableError
    try:
        from cookie.get_douyin_cookie import capture_cookies
        dy_cookies, dy_live_cookies, output_path = await asyncio.get_event_loop().run_in_executor(
            None, lambda: capture_cookies(write_env=True, auto_confirm=True)
        )
        return format_summary({
            "status": status_label,
            "dy_cookies_len": len(dy_cookies),
            "dy_live_cookies_len": len(dy_live_cookies),
            "cookie_count": len(dy_cookies.split(";")),
            "path": str(output_path),
        }, time.time() - t0)
    except CookieBrowserUnavailableError as e:
        raise HTTPException(409, f"{e} 可使用「导入 Cookie」保存已有登录信息。") from None
    except Exception as e:
        raise safe_http_error(e, context=context)

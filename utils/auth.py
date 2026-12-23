# coding=utf-8
"""
Web UI 认证模块。

默认行为（安全优先）：
- 设置了 DOUYIN_GET_ACCESS_KEY 后一律强制 Bearer 认证——包括本机监听，
  防止反代/隧道把外网流量转到 127.0.0.1 时密钥形同虚设；浏览器也可使用登录会话。
- 未配置密钥时，仅当监听本机地址（127.0.0.1 / localhost / ::1）才允许
  免认证（向后兼容，保证服务可用）；监听外网地址则必须配置密钥，否则拒绝启动。
- 显式设置 DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH=1 且监听本机地址时，
  即使已配置密钥也允许本机免认证（仅限本机部署，需自行评估风险）。
- DOUYIN_GET_FORCE_AUTH=1 时无条件强制 Bearer 认证（最高优先级）。

用法：
    from utils.auth import require_auth

    @app.get("/api/example")
    async def api_example(_auth: bool = Depends(require_auth)):
        ...
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

_LOCALHOST_ADDRS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
# Starlette/FastAPI TestClient reports this virtual host in scope["server"].
_TEST_TRANSPORT_ADDRS: frozenset[str] = frozenset({"testserver"})
_DEFAULT_LISTEN_HOST = "127.0.0.1"
_LOCAL_BYPASS_ENV = "DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH"
_FORCE_AUTH_ENV = "DOUYIN_GET_FORCE_AUTH"

_http_bearer = HTTPBearer(auto_error=False)
auth_router = APIRouter(prefix="/auth", include_in_schema=False)
SESSION_COOKIE = "douyin_get_session"
SESSION_TTL = 12 * 60 * 60
# ponytail: 单 worker 内存会话；重启需重新登录，多 worker 时再迁移至共享存储。
_sessions: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_login_attempts: OrderedDict[str, tuple[float, int]] = OrderedDict()
_session_lock = threading.Lock()


def _request_origin(request: Request) -> str:
    # Docker 反代可能不在 Uvicorn 的可信代理列表中；显式配置公网来源以正确识别 HTTPS。
    return os.getenv("DOUYIN_GET_PUBLIC_ORIGIN", "").strip().rstrip("/") or str(request.base_url).rstrip("/")


def _check_origin(request: Request, *, required: bool = False) -> None:
    origin = request.headers.get("origin")
    if (request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
            or (origin is None and required)
            or (origin is not None and origin != _request_origin(request))):
        raise HTTPException(status_code=403, detail="不允许跨站请求")


def _valid_session(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE, "")
    with _session_lock:
        session = _sessions.get(token)
        if session is None:
            return False
        expires, key_hash = session
        if expires <= time.time() or key_hash != hashlib.sha256(get_access_key().encode("utf-8")).digest():
            _sessions.pop(token, None)
            return False
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        _check_origin(request, required=True)
    return True


@auth_router.get("/session")
async def session_status(request: Request):
    await authenticate_request(request)
    return {"required": _auth_required()}


@auth_router.post("/login")
async def login(request: Request):
    _check_origin(request)
    key = get_access_key()
    if not key:
        raise HTTPException(status_code=503, detail="服务尚未配置访问密码")
    # 只信任 ASGI 的客户端地址；不直接读取用户可伪造的 X-Forwarded-For。
    peer = request.client.host if request.client else "unknown"
    now = time.time()
    with _session_lock:
        until, attempts = _login_attempts.get(peer, (now + 60, 0))
        if until <= now:
            until, attempts = now + 60, 0
        if attempts >= 5:
            raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试",
                                headers={"Retry-After": str(max(1, int(until - now) + 1))})
        _login_attempts[peer] = (until, attempts + 1)
        _login_attempts.move_to_end(peer)
        if len(_login_attempts) > 2048:
            _login_attempts.popitem(last=False)

    # 在 JSON 解析前限制实际请求体大小；错误响应不回显用户输入的密码。
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise HTTPException(status_code=413, detail="登录请求过大")
        body.extend(chunk)
    try:
        payload = json.loads(body)
        password = payload.get("password") if isinstance(payload, dict) else None
    except (ValueError, UnicodeError, RecursionError):
        password = None
    if not isinstance(password, str) or not password or len(password) > 1024:
        raise HTTPException(status_code=400, detail="请输入有效的访问密码")
    try:
        password_bytes = password.encode("utf-8")
    except UnicodeError:
        raise HTTPException(status_code=400, detail="请输入有效的访问密码") from None
    if not hmac.compare_digest(password_bytes, key.encode("utf-8")):
        raise HTTPException(status_code=401, detail="密码错误，请重试")

    token = secrets.token_urlsafe(32)
    with _session_lock:
        _login_attempts.pop(peer, None)
        _sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
        for old_token, (expires, _) in list(_sessions.items()):
            if expires <= now:
                _sessions.pop(old_token, None)
        if len(_sessions) >= 1024:
            _sessions.popitem(last=False)
        _sessions[token] = (now + SESSION_TTL, hashlib.sha256(key.encode("utf-8")).digest())
    response = JSONResponse({"success": True})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True,
                        secure=_request_origin(request).startswith("https://"), samesite="strict", path="/")
    return response


@auth_router.post("/logout")
async def logout(request: Request):
    _check_origin(request, required=True)
    with _session_lock:
        _sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
    response = JSONResponse({"success": True})
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True,
                           secure=_request_origin(request).startswith("https://"), samesite="strict")
    return response


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------

def get_listen_host() -> str:
    """返回配置的监听地址；未设置或为空白时回退 127.0.0.1。

    空串不能原样返回：uvicorn/socket 会把 "" 当作 0.0.0.0（绑全网卡），
    而认证判定又曾把 "" 视为本机，二者叠加即"绑全网卡且免认证"。
    """
    value = os.getenv("DOUYIN_GET_HOST", "").strip()
    return value or _DEFAULT_LISTEN_HOST


def allow_localhost_auth_bypass() -> bool:
    """Whether an operator explicitly opted into unauthenticated localhost use."""
    return os.getenv(_LOCAL_BYPASS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def force_auth_enabled() -> bool:
    """Whether Bearer auth is required even for localhost deployments."""
    return os.getenv(_FORCE_AUTH_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _host_only(value: str) -> str:
    """Strip a port from ``host:port`` / ``[::1]:port``; tolerate bare hosts."""
    raw = (value or "").strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    if raw.count(":") == 1:
        return raw.rsplit(":", 1)[0]
    return raw


def _is_loopback_address(value: str) -> bool:
    host = _host_only(value)
    return host in _LOCALHOST_ADDRS or host in _TEST_TRANSPORT_ADDRS


def _served_host(request: Request | None) -> str:
    """Return the local address the ASGI server accepted this connection on.

    Uvicorn fills ``scope["server"]`` with the accepted socket's local address,
    so a client reaching a ``0.0.0.0`` bind from the network is reported with
    the LAN address and cannot be treated as a localhost deployment. Bind
    declarations that never appear in a request are handled separately by
    :func:`verify_startup_safety`. Falls back to the configured env value when
    the server reports nothing.
    """
    if request is not None:
        server = request.scope.get("server")
        if isinstance(server, (tuple, list)) and server:
            host = str(server[0] or "").strip()
            if host:
                return host
    return get_listen_host()


def _declared_startup_hosts(argv: list[str] | None = None) -> list[str]:
    """Collect bind hosts declared by common ASGI launchers, argv or environment."""
    args = list(sys.argv[1:] if argv is None else argv)
    hosts: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        matched = False
        for flag in ("--host", "--bind", "-b"):
            if arg == flag and i + 1 < len(args):
                hosts.append(args[i + 1])
                i += 1
                matched = True
                break
            if arg.startswith(flag + "="):
                hosts.append(arg.split("=", 1)[1])
                matched = True
                break
        if matched:
            i += 1
            continue
        i += 1
    env_host = os.getenv("UVICORN_HOST", "").strip()
    if env_host:
        hosts.append(env_host)
    return [
        host for host in hosts
        if host.strip() and not host.strip().lower().startswith(("unix:", "fd:", "file:"))
    ]


def is_localhost_deployment(request: Request | None = None) -> bool:
    """当前部署是否仅监听本机地址。

    有请求上下文时以 ASGI 服务器实际绑定的地址为准；否则回退到
    ``DOUYIN_GET_HOST``（启动期与单测场景）。
    """
    return _is_loopback_address(_served_host(request))


def get_access_key() -> str:
    """返回配置的访问密钥（可能为空字符串）。"""
    return os.getenv("DOUYIN_GET_ACCESS_KEY", "").strip()


def _auth_required(request: Request | None = None) -> bool:
    """Whether the current process must enforce Bearer authentication.

    安全优先的默认行为：
    - DOUYIN_GET_FORCE_AUTH=1 → 无条件强制认证；
    - 已配置 DOUYIN_GET_ACCESS_KEY → 默认强制认证（无论本机/外网），
      仅当同时设置 DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH=1 且为本机监听时豁免；
    - 未配置密钥 → 本机监听免认证（向后兼容），非本机监听强制认证。

    传入 ``request`` 时以服务器实际绑定地址判定，避免用环境变量启动
    （如 ``UVICORN_HOST=0.0.0.0``）绕过本机免认证判定。
    """
    if force_auth_enabled():
        return True
    if get_access_key():
        # 已配置密钥 → 默认强制认证，避免密钥形同虚设（本机监听不豁免）
        if allow_localhost_auth_bypass() and is_localhost_deployment(request):
            return False
        return True
    if not is_localhost_deployment(request):
        return True
    return False


async def require_auth(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_http_bearer),
) -> bool:
    """FastAPI 依赖：验证请求是否已通过认证。

    本机监听且未强制认证时跳过；否则校验 Bearer 或浏览器会话。
    校验通过返回 True。
    """
    return _validate_credentials(credentials, request)


async def authenticate_request(request: Request) -> bool:
    """Use the route's authentication policy before a middleware reads the body."""
    return _validate_credentials(await _http_bearer(request), request)


def _validate_credentials(credentials: Optional[HTTPAuthorizationCredentials], request: Request | None = None) -> bool:
    if not _auth_required(request):
        # 本机免登录不代表允许任意网页读写。浏览器提供来源时必须同源；
        # 无浏览器来源头的 CLI 调用继续兼容。GET 同样校验，避免外站页面
        # 借 <img>/<link> 触发全量媒体扫描等高开销接口。
        if request is not None:
            _check_origin(request)
        return True

    access_key = get_access_key()
    if not access_key:
        raise HTTPException(
            status_code=503,
            detail="Service not available — access key not configured",
        )

    if credentials is None:
        if request is not None and _valid_session(request):
            return True
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # hmac.compare_digest 只接受 ASCII str 或 bytes；密钥/令牌含非 ASCII 字符时
    # 直接比较 str 会抛 TypeError（表现为 500）。统一按 UTF-8 字节比较。
    if not hmac.compare_digest(
        credentials.credentials.encode("utf-8"), access_key.encode("utf-8")
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid access key",
        )

    return True


def verify_startup_safety() -> None:
    """在服务启动时校验安全配置。

    若需要认证但未配置密钥或密钥过短，打印错误并退出。
    免认证（未配置密钥且本机监听，或显式豁免）时提醒反代风险。

    除 ``DOUYIN_GET_HOST`` 外还检查启动器声明的绑定地址（``--host`` /
    ``--bind`` / ``-b`` / ``UVICORN_HOST``），防止用环境变量把服务绑到
    全网卡却仍按本机部署免认证。
    """
    listen_host = get_listen_host()
    access_key = get_access_key()
    external_declared = [
        host for host in _declared_startup_hosts() if not _is_loopback_address(host)
    ]
    need_auth = _auth_required() or bool(external_declared)
    bound_host = external_declared[0] if external_declared else listen_host

    if not need_auth:
        if access_key and allow_localhost_auth_bypass():
            hint = (
                "已配置 DOUYIN_GET_ACCESS_KEY，但 DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH=1 "
                "豁免了本机监听的认证"
            )
        else:
            hint = "未配置 DOUYIN_GET_ACCESS_KEY（本机监听默认免认证）"
        print(
            f"WARNING: Web UI listening on {listen_host!r} without API auth. "
            f"原因：{hint}。"
            "请勿通过反代/隧道把 127.0.0.1 暴露到外网；若需暴露，请设置 "
            "DOUYIN_GET_ACCESS_KEY（配置后默认强制认证）或 DOUYIN_GET_FORCE_AUTH=1。",
            file=sys.stderr,
        )
        return

    if not access_key:
        print(
            "ERROR: Authentication is required "
            f"(host={bound_host!r}, force_auth={force_auth_enabled()}) "
            "but DOUYIN_GET_ACCESS_KEY is not configured.\n"
            "Refusing to start for security reasons.\n"
            "Set DOUYIN_GET_ACCESS_KEY to a secret token (≥16 characters) and restart.",
            file=sys.stderr,
        )
        raise RuntimeError("Unsafe web server startup configuration")

    if len(access_key) < 16:
        print(
            "ERROR: DOUYIN_GET_ACCESS_KEY must be at least 16 characters long "
            f"(currently {len(access_key)}).\n"
            "Refusing to start for security reasons.",
            file=sys.stderr,
        )
        raise RuntimeError("Unsafe web server startup configuration")

    if allow_localhost_auth_bypass() and is_localhost_deployment() and not external_declared:
        print(
            f"WARNING: Web UI is listening on {listen_host!r} with "
            "DOUYIN_GET_ALLOW_LOCALHOST_NO_AUTH=1 — 本机 API 免认证，"
            "请勿通过反代/隧道暴露到外网。",
            file=sys.stderr,
        )
        return

    print(
        f"WARNING: Web UI is listening on {bound_host!r} — "
        "已配置访问密码，控制台与所有 API 均要求有效的登录会话或 Bearer token。",
        file=sys.stderr,
    )

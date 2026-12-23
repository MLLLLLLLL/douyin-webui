# coding=utf-8
"""
douyin_get Web UI — FastAPI 服务入口
Usage: python web_server.py
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import sys
import threading
import time
from pathlib import Path

# ——— path setup ———
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bootstrap import ensure_src_path
ensure_src_path(PROJECT_ROOT)

# ——— FastAPI ———
from fastapi import APIRouter, FastAPI, HTTPException, Depends, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

# ——— security imports ———
from utils.auth import auth_router, authenticate_request, get_listen_host, require_auth, verify_startup_safety

# 与 utils/error_handling.py 共用同一 logger，便于按模块名统一过滤服务端错误日志
_logger = logging.getLogger("web_server.errors")

# ——— 音频转写 / 工作流：运行时单例由 api.runtime 持有，lifespan 与路由共用 ———
from api.runtime import (
    ensure_transcribe_store as _ensure_transcribe_store,
    ensure_transcribe_worker as _ensure_transcribe_worker,
    ensure_workflow_store as _ensure_workflow_store,
    ensure_workflow_worker as _ensure_workflow_worker,
)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Refuse unsafe ASGI startup before the app accepts any API request."""
    # 命令行 --host/--port 必须与认证判定配置一致（防 `uvicorn --host 0.0.0.0`
    # 绕过本机免认证判定）；pytest/TestClient 场景 argv 无 --host/--port，自动跳过
    try:
        _validate_listen_args()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
    verify_startup_safety()
    # ── 直播监听:清理上次运行遗留的监控状态(仅清理、不恢复;孤儿 JSONL 由留存策略统一回收) ──
    from dy_live.server import cleanup_monitors_on_startup, cleanup_expired_logs
    cleaned = cleanup_monitors_on_startup()
    if cleaned:
        print(f"[startup] Cleaned up {cleaned} monitor state(s) from a previous run.", file=sys.stderr)

    # ── P1-5:启动时执行一次留存清理,并启动每日清理线程 ──
    expired = cleanup_expired_logs()
    if expired:
        print(f"[startup] Retention cleanup removed {expired} expired log file(s).", file=sys.stderr)

    def _retention_loop():
        while True:
            time.sleep(86400)  # 每 24 小时
            try:
                removed = cleanup_expired_logs()
                if removed:
                    print(f"[retention] daily cleanup removed {removed} file(s).", file=sys.stderr)
            except Exception as exc:
                print(f"[retention] daily cleanup failed: {exc}", file=sys.stderr)

    threading.Thread(target=_retention_loop, daemon=True, name="live-retention-cleanup").start()

    # ── ASR 模型预下载 ──
    _preload_models = os.environ.get("ASR_PRELOAD_MODELS", "").strip()
    if _preload_models:
        _preload_list = [m.strip() for m in _preload_models.split(",") if m.strip()]
        if _preload_list:
            print(f"[startup] ASR 预下载模型: {', '.join(_preload_list)}", file=sys.stderr)

            def _preload_worker():
                from services.asr.local_whisper import preload_model
                from services.asr.config import ASRConfig
                models_dir = ASRConfig.from_env().models_dir
                for name in _preload_list:
                    try:
                        preload_model(name, models_dir=models_dir)
                    except Exception as e:
                        print(f"[startup] 预下载失败 ({name}): {e}", file=sys.stderr)

            threading.Thread(target=_preload_worker, daemon=True, name="asr-preload").start()

    # ── Cookie/密钥存储权限加固（datas/secrets、datas/cookie）──
    try:
        from cookie.get_douyin_cookie import harden_private_storage
        hardened = harden_private_storage()
        if hardened:
            print(f"[startup] 已加固 {hardened} 个敏感路径权限（datas/secrets、datas/cookie 目录与文件）。", file=sys.stderr)
    except Exception as exc:
        print(f"[startup] harden_private_storage failed: {exc}", file=sys.stderr)

    # ── 操作日志：把上次运行遗留的 running 记录收尾为 interrupted ──
    try:
        from services.collect.database import SQLiteDatabase
        from services.history_db import HistoryDatabase
        # 首次启动也需建好共享库与历史表，不能依赖先执行一次采集。
        SQLiteDatabase()
        interrupted = HistoryDatabase().mark_interrupted_on_startup()
        if interrupted:
            print(f"[startup] Marked {interrupted} interrupted operation(s) from a previous run.", file=sys.stderr)
    except Exception as exc:
        print(f"[startup] mark interrupted ops failed: {exc}", file=sys.stderr)

    # ── 音频转写：启动单 worker + 重启恢复 ──
    _t_worker = None
    try:
        _t_store = _ensure_transcribe_store()
        _pending = _t_store.recover_on_startup()
        if _pending:
            print(
                f"[startup] Re-queued {len(_pending)} transcribe task(s) from a previous run.",
                file=sys.stderr,
            )
        # 存量终态转写任务补写操作日志（幂等，audit_key 去重），
        # 让历史页从首次启动起就包含历史转写记录
        try:
            migrated = sum(
                1
                for item in _t_store.list_tasks(limit=1000)["items"]
                if _t_store.ensure_operation_logged(item.get("task_id") or "")
            )
            if migrated:
                print(f"[startup] Backfilled {migrated} transcribe operation(s).", file=sys.stderr)
        except Exception as exc:
            print(f"[startup] transcribe backfill failed: {exc}", file=sys.stderr)
        _t_worker = _ensure_transcribe_worker()
        for _tid in _pending:
            _t_worker.submit(_tid)
    except Exception as exc:
        print(f"[startup] transcribe worker init failed: {exc}", file=sys.stderr)

    # ── 采集转写工作流：独立 worker + 持久化恢复 ──
    _wf_worker = None
    try:
        _wf_worker = _ensure_workflow_worker()
        _wf_worker.recover_on_startup()
    except Exception as exc:
        print(f"[startup] transcribe workflow worker init failed: {exc}", file=sys.stderr)

    live_api.start_watch_manager()

    yield

    from dy_live.server import shutdown_monitors
    await asyncio.to_thread(live_api.stop_watch_manager)
    await asyncio.to_thread(shutdown_monitors)
    # 最终收尾完成后更新活动标记，正常关闭不会被当作异常中断。
    await asyncio.to_thread(live_api.finalize_watch_manager)

    if _wf_worker is not None:
        try:
            _wf_worker.stop()
        except Exception as exc:
            print(f"[shutdown] transcribe workflow worker stop failed: {exc}", file=sys.stderr)

    # ── shutdown：停止音频转写 worker（等待当前任务安全点退出）──
    if _t_worker is not None:
        try:
            _t_worker.stop()
        except Exception as exc:
            print(f"[shutdown] transcribe worker stop failed: {exc}", file=sys.stderr)

    # ── shutdown：释放共享采集线程池与数据库连接 ──
    try:
        from main import shutdown_shared_executor
        shutdown_shared_executor(wait=True)
    except Exception as exc:
        print(f"[shutdown] shared executor shutdown failed: {exc}", file=sys.stderr)
    try:
        from services.history_db import shutdown_connections
        shutdown_connections()
    except Exception as exc:
        print(f"[shutdown] history_db connections shutdown failed: {exc}", file=sys.stderr)


# 文档/Schema 路由（/docs /redoc /openapi.json）默认公开，与 /api 的认证策略
# 不一致；这里显式关闭默认注册，文件尾部以带 require_auth 依赖的自定义路由重新挂载。
app = FastAPI(
    title="douyin_get Web Console",
    version="1.0.0",
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
api_router = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])
app.include_router(auth_router)

# ——— Host 校验（防 DNS rebinding）———
_ALLOWED_HOST_DEFAULTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _parse_host_header(host: str) -> str:
    """提取 Host 头中的主机名（兼容 [::1]:8000 / host:port 形式）。"""
    value = (host or "").strip().lower()
    if value.startswith("["):
        # IPv6 字面量，如 [::1]:8000
        end = value.find("]")
        return value[1:end] if end != -1 else value
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _allowed_hosts() -> set[str]:
    """允许的 Host 集合：本机回环 + 配置监听地址 + 反代手动放行列表。"""
    hosts = set()
    raw_items = list(_ALLOWED_HOST_DEFAULTS)
    # 监听地址的解析只保留 utils.auth.get_listen_host 一处（空值语义见该函数）。
    raw_items.append(get_listen_host())
    for item in os.environ.get("DOUYIN_GET_ALLOWED_HOSTS", "").split(","):
        item = item.strip()
        if item:
            raw_items.append(item)
    for item in raw_items:
        parsed = _parse_host_header(item)
        if parsed:
            hosts.add(parsed)
    return hosts


def _validate_listen_args(argv: list[str] | None = None) -> None:
    """校验命令行 --host/--port 与认证判定配置（环境变量）一致。

    认证安全判定（utils.auth.is_localhost_deployment）只读 DOUYIN_GET_HOST
    环境变量；若直接 `uvicorn web_server:app --host 0.0.0.0` 启动，实际监听
    全网卡却被判定为本机部署，无密钥时会形成免认证绕过。因此仅当 argv 中出现
    --host/--port（支持 `--host X` 与 `--host=X` 两种写法，--port 同理）时，
    校验其与 DOUYIN_GET_HOST/DOUYIN_GET_PORT（默认 127.0.0.1/8000）一致，
    不一致即抛 RuntimeError 拒绝启动。pytest/TestClient 场景 argv 不含
    --host/--port，校验自动跳过，不影响测试。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    cli_host: str | None = None
    cli_port: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--host="):
            cli_host = arg.split("=", 1)[1]
        elif arg == "--host":
            if i + 1 < len(args):
                cli_host = args[i + 1]
                i += 1
        elif arg.startswith("--port="):
            cli_port = arg.split("=", 1)[1]
        elif arg == "--port":
            if i + 1 < len(args):
                cli_port = args[i + 1]
                i += 1
        i += 1

    if cli_host is None and cli_port is None:
        return  # 未显式指定监听参数（如 pytest/TestClient），无需校验

    env_host = get_listen_host()  # 与认证判定同源：空白值同样回退 127.0.0.1
    env_port = os.getenv("DOUYIN_GET_PORT", "8000").strip()

    # 环境变量可能带端口（如 127.0.0.1:8000），提取纯 host 再比较
    if cli_host is not None and _parse_host_header(env_host).lower() != cli_host.strip().lower():
        raise RuntimeError(
            f"命令行 --host {cli_host!r} 与 DOUYIN_GET_HOST={env_host!r} 不一致。"
            "认证安全判定以 DOUYIN_GET_HOST 为准（默认 127.0.0.1）："
            "请设置环境变量 DOUYIN_GET_HOST 与 --host 保持一致后重启，"
            "或去掉 --host 参数按环境变量启动。"
        )
    if cli_port is not None and env_port != cli_port.strip():
        raise RuntimeError(
            f"命令行 --port {cli_port!r} 与 DOUYIN_GET_PORT={env_port!r} 不一致。"
            "请设置环境变量 DOUYIN_GET_PORT 与 --port 保持一致后重启，"
            "或去掉 --port 参数按环境变量启动。"
        )


# 草稿上传的 Content-Length 预检：Starlette MultiPartParser 会在端点执行前把整个
# 文件 spool 到临时文件，FastAPI 也是先解析 body 再解 dependencies。
# 此中间件是第一道防线：在读取 body 之前按声明的 Content-Length 拦截。
# 写盘循环（_write_upload_limited）是第二道防线：按实际写入字节数限额，
# 防止 Content-Length 偏小或分块传输绕过预检。
# 注册在 _host_header_check 之前 → 位于其内层，非白名单 Host 仍先得到 400。
_UPLOAD_GUARD_PATHS = frozenset({"/api/transcribe/upload-draft"})


def _upload_guard_response(status_code: int, code: str, message: str) -> JSONResponse:
    # Connection: close 让 uvicorn（h11）在响应后关闭连接，主动终止客户端仍在发送的上传体
    return JSONResponse(
        status_code=status_code,
        content={"detail": {"code": code, "message": message}},
        headers={"Connection": "close"},
    )


# FastAPI 在 solve_dependencies（即 require_auth）之前就会读取并解析请求体，
# 因此认证依赖无法保护内存。除草稿上传（有独立的更大上限）外，所有 /api、
# /auth 写请求都必须声明一个受限的 Content-Length；分块传输直接拒绝，避免
# 无上限读入。
_BODY_LIMIT_ENV = "DOUYIN_GET_MAX_REQUEST_BODY_BYTES"
_DEFAULT_MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024


def _max_request_body_bytes() -> int:
    raw = os.environ.get(_BODY_LIMIT_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
    return _DEFAULT_MAX_REQUEST_BODY_BYTES


@app.middleware("http")
async def _request_body_size_guard(request: Request, call_next):
    """在框架解析请求体之前，对 JSON API 写请求执行全局大小上限。"""
    path = request.url.path
    if (
        request.method in {"POST", "PUT", "PATCH"}
        and path.startswith(("/api/", "/auth/"))
        and path not in _UPLOAD_GUARD_PATHS
    ):
        raw_length = request.headers.get("content-length")
        if raw_length is None:
            if "chunked" in request.headers.get("transfer-encoding", "").lower():
                return _upload_guard_response(
                    411, "length_required", "请求必须携带 Content-Length"
                )
        else:
            try:
                declared = int(raw_length)
            except ValueError:
                declared = -1
            if declared < 0:
                return _upload_guard_response(
                    400, "invalid_content_length", "Content-Length 无效"
                )
            limit = _max_request_body_bytes()
            if declared > limit:
                return _upload_guard_response(
                    413,
                    "request_too_large",
                    f"请求体超过大小限制（{limit} 字节）",
                )
    return await call_next(request)


@app.middleware("http")
async def _upload_content_length_guard(request: Request, call_next):
    """对草稿上传接口在读取请求体之前校验 Content-Length（缺失 411 / 超限 413）。"""
    if request.method == "POST" and request.url.path in _UPLOAD_GUARD_PATHS:
        from douyin_get.core.media_limits import max_upload_bytes

        if os.environ.get("DOUYIN_GET_DISABLE_MEDIA_UPLOAD", "").lower() in {"1", "true", "yes", "on"}:
            return _upload_guard_response(403, "upload_disabled", "此部署已关闭媒体上传")
        raw_length = request.headers.get("content-length")
        if raw_length is None:
            return _upload_guard_response(411, "length_required", "上传请求必须携带 Content-Length")
        try:
            declared = int(raw_length)
        except ValueError:
            declared = -1
        if declared < 0:
            return _upload_guard_response(400, "invalid_content_length", "Content-Length 无效")
        max_bytes = max_upload_bytes()
        if declared > max_bytes:
            return _upload_guard_response(
                413, "upload_too_large", f"上传文件超过大小限制（{max_bytes} 字节）"
            )
        try:
            await authenticate_request(request)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail},
                                headers={**(exc.headers or {}), "Connection": "close"})
    return await call_next(request)


@app.middleware("http")
async def _host_header_check(request: Request, call_next):
    """拒绝非白名单 Host 的请求，防止 DNS rebinding 访问本机服务。"""
    host = request.headers.get("host", "")
    if _parse_host_header(host) not in _allowed_hosts():
        return Response("Invalid Host header", status_code=400)
    return await call_next(request)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Add baseline security headers (CSP + X-Content-Type-Options) to every response."""
    response = await call_next(request)
    if request.url.path.startswith(("/auth/", "/api/")):
        response.headers["Cache-Control"] = "no-store"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # 旧版界面从 Google Fonts 加载字体；新 React 界面使用构建产物中的本地字体。
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "media-src 'self' blob:; frame-ancestors 'none'; "
        "base-uri 'self'; object-src 'none'; form-action 'self'",
    )
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    return response

from douyin_get.core.paths import get_bundle_root

static_dir = get_bundle_root() / "static"

# /static 只服务白名单扩展名，避免暴露 __pycache__/*.proto/*_pb2.py 等内部文件
_ALLOWED_STATIC_EXTENSIONS = frozenset({
    ".html", ".js", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif",
    ".ico", ".webp", ".woff", ".woff2", ".ttf",
})


class NoCacheStaticFiles(StaticFiles):
    """Avoid sticky browser cache while the console UI is iterated."""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        # 白名单扩展名之外的文件一律 404（不暴露文件是否存在）
        if Path(path).suffix.lower() not in _ALLOWED_STATIC_EXTENSIONS:
            return Response(status_code=404)
        if Path(path).suffix.lower() == ".html" and Path(path).name != "login.html":
            try:
                await authenticate_request(Request(scope))
            except HTTPException as exc:
                if exc.status_code not in {401, 403}:
                    raise
                return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
        response = await super().get_response(path, scope)
        # HTML/CSS/JS should always revalidate during local development.
        if path.endswith((".html", ".css", ".js")):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response


app.mount("/static", NoCacheStaticFiles(directory=str(static_dir)), name="static")


# Static files
# ——————————————————————————————————————————

# Keep the authentication policy at router level so a newly added API endpoint
# cannot silently omit it. Individual Depends(require_auth) parameters remain
# for backwards-compatible test overrides and are cached by FastAPI.
from services.device_downloads import create_download_router

from api import asr as asr_api
from api import cookie as cookie_api
from api import dashboard as dashboard_api
from api import data as data_api
from api import history as history_api
from api import live as live_api
from api import settings as settings_api
from api import transcribe as transcribe_api

api_router.include_router(dashboard_api.router)
api_router.include_router(asr_api.router)
api_router.include_router(transcribe_api.router)
api_router.include_router(data_api.router)
api_router.include_router(live_api.router)
api_router.include_router(cookie_api.router)
api_router.include_router(history_api.router)
api_router.include_router(settings_api.router)
api_router.include_router(create_download_router(_ensure_workflow_store, _ensure_transcribe_store))
app.include_router(api_router)


# ——————————————————————————————————————————
# API 文档 / Schema 路由（同样要求认证）
# ——————————————————————————————————————————

# 默认 /docs、/redoc、/openapi.json 未挂认证（P2：文档路由未认证）。这里以
# 与 /api 相同的 require_auth 依赖重新注册；未配置访问密钥的本机部署由
# require_auth 自动放行，开发体验不变。测试同样通过
# app.dependency_overrides[require_auth] 控制这三个路由的认证行为。

_DOCS_TITLE = "douyin_get Web Console"


@app.get("/docs", include_in_schema=False, dependencies=[Depends(require_auth)])
async def _api_docs_ui():
    from fastapi.openapi.docs import get_swagger_ui_html

    return get_swagger_ui_html(openapi_url="/openapi.json", title=_DOCS_TITLE)


@app.get("/redoc", include_in_schema=False, dependencies=[Depends(require_auth)])
async def _api_redoc_ui():
    from fastapi.openapi.docs import get_redoc_html

    return get_redoc_html(openapi_url="/openapi.json", title=_DOCS_TITLE)


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(require_auth)])
async def _api_openapi_json():
    from fastapi.responses import JSONResponse

    # app.openapi() 与 FastAPI 默认行为一致（生成并缓存 schema），
    # 仅入口改为带认证的自定义路由
    return JSONResponse(app.openapi())


@app.get("/")
async def root(request: Request):
    authenticated = True
    try:
        await authenticate_request(request)
    except HTTPException as exc:
        if exc.status_code not in {401, 403}:
            raise
        authenticated = False
    page = static_dir / "react" / ("index.html" if authenticated else "login.html")
    if not page.is_file():
        return JSONResponse(
            {"success": False, "detail": "前端未构建：请先运行 npm run build --prefix frontend"},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )
    return FileResponse(
        str(page),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/legacy", include_in_schema=False)
async def legacy_page():
    """旧原生前端已移除；保留 308 兼容书签与外部链接。"""
    return RedirectResponse("/", status_code=308, headers={"Cache-Control": "no-store"})


@app.get("/login", include_in_schema=False)
async def login_page(request: Request):
    response = await root(request)
    if isinstance(response, FileResponse) and Path(response.path).name == "index.html":
        return RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
    return response


# ——————————————————————————————————————————
# Entry point
# ——————————————————————————————————————————

if __name__ == "__main__":
    import uvicorn

    # 命令行监听参数必须与认证判定配置一致（防 `--host 0.0.0.0` 绕过本机免认证）
    try:
        _validate_listen_args()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    # 启动前安全校验：非本机监听必须配置访问密钥
    verify_startup_safety()

    host = get_listen_host()  # 空白值回退 127.0.0.1，避免 uvicorn 把 "" 当作 0.0.0.0
    port = int(os.getenv("DOUYIN_GET_PORT", "8000"))
    uvicorn.run("web_server:app", host=host, port=port, reload=False)

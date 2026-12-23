# coding: utf-8
"""抖音请求签名与 Cookie 辅助。"""

from __future__ import annotations

import hashlib
import threading
from functools import partial

import execjs
import execjs._external_runtime as execjs_external_runtime

from bootstrap import ensure_src_path

ensure_src_path()

from douyin_get.core.cookies import generate_ms_token, parse_cookie_string
from douyin_get.core.paths import get_bundle_root, get_static_root
from douyin_get.core.signing import resolve_execjs_cwd


def _configure_execjs_utf8_popen() -> None:
    """Make Node subprocess input UTF-8 even when ExecJS was imported first.

    ExecJS caches ``Popen`` from ``subprocess`` at import time (``from
    subprocess import Popen``), so patching ``subprocess.Popen`` globally
    would neither help ExecJS nor be safe for other subprocess callers
    (e.g. stream-processing binary pipes). Patch the ExecJS runtime's own
    Popen reference instead.
    """
    current_popen = execjs_external_runtime.Popen
    if getattr(current_popen, "_douyin_get_utf8", False):
        return
    utf8_popen = partial(current_popen, encoding="utf-8")
    setattr(utf8_popen, "_douyin_get_utf8", True)
    execjs_external_runtime.Popen = utf8_popen


_configure_execjs_utf8_popen()


def _friendly_execjs_error(exc: Exception, context: str) -> RuntimeError:
    return RuntimeError(f"{context} failed: {exc}")


static_root = get_static_root()
bundle_root = get_bundle_root()

# 直播签名脚本放在非公开目录；a_bogus 请求签名链路已无调用方，
# 不再在 import 时编译 552KB 的 dy_ab.js。
sign_js_dir = bundle_root / 'third_party' / 'js'
node_modules = resolve_execjs_cwd(static_root / 'node_modules', static_root, bundle_root)
sign_path = sign_js_dir / 'dy_live_sign.js'

_sign_js = None
_sign_js_lock = threading.Lock()


def _get_sign_js():
    """懒编译直播签名脚本：不监听直播的进程不必为 Node 启动付费。"""
    global _sign_js
    if _sign_js is None:
        with _sign_js_lock:
            if _sign_js is None:
                _sign_js = execjs.compile(sign_path.read_text(encoding='utf-8'), cwd=node_modules)
    return _sign_js


def trans_cookies(cookies_str):
    return parse_cookie_string(cookies_str)


def generate_msToken(randomlength=107):
    return generate_ms_token(randomlength)


def generate_signature(room_id, user_unique_id):
    raw_string = f"live_id=1,aid=6383,version_code=180800,webcast_sdk_version=1.0.15,room_id={room_id},sub_room_id=,sub_channel_id=,did_rule=3,user_unique_id={user_unique_id},device_platform=web,device_type=,ac=,identity=audience"
    x_ms_stub = hashlib.md5(raw_string.encode("utf-8")).hexdigest()
    try:
        result = _get_sign_js().call("get_signature", x_ms_stub)
        return result.get("X-Bogus")
    except Exception as exc:
        raise _friendly_execjs_error(exc, "Douyin live signature generation") from exc


from __future__ import annotations

import urllib.parse

from collections.abc import Callable, Mapping

from typing import Any

WEB_FINGERPRINT: dict[str, str] = {

    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
    ),

    "sec_ch_ua": '"Not A(Brand";v="8", "Chromium";v="132", "Google Chrome";v="132"',

    "version_code": "290100",

    "version_name": "29.1.0",

    "update_version_code": "290100",

    "browser_name": "Chrome",

    "browser_version": "132.0.0.0",

    "engine_name": "Blink",

    "engine_version": "132.0.0.0",

    "screen_width": "1920",

    "screen_height": "1080",

    "cpu_core_num": "16",

    "device_memory": "8",

}

DEFAULT_WEB_USER_AGENT: str = WEB_FINGERPRINT["user_agent"]

COMMON_WEB_PARAMS: dict[str, str] = {

    "device_platform": "webapp",

    "aid": "6383",

    "channel": "channel_pc_web",

    "update_version_code": WEB_FINGERPRINT["update_version_code"],

    "pc_client_type": "1",

    "pc_libra_divert": "Windows",

    "version_code": WEB_FINGERPRINT["version_code"],

    "version_name": WEB_FINGERPRINT["version_name"],

    "cookie_enabled": "true",

    "screen_width": WEB_FINGERPRINT["screen_width"],

    "screen_height": WEB_FINGERPRINT["screen_height"],

    "browser_language": "zh-CN",

    "browser_platform": "Win32",

    "browser_name": WEB_FINGERPRINT["browser_name"],

    "browser_version": WEB_FINGERPRINT["browser_version"],

    "browser_online": "true",

    "engine_name": WEB_FINGERPRINT["engine_name"],

    "engine_version": WEB_FINGERPRINT["engine_version"],

    "os_name": "Windows",

    "os_version": "10",

    "cpu_core_num": WEB_FINGERPRINT["cpu_core_num"],

    "device_memory": WEB_FINGERPRINT["device_memory"],

    "platform": "PC",

    "downlink": "10",

    "effective_type": "4g",

    "round_trip_time": "50",

}

BATCH_WEB_HEADERS: dict[str, str] = {

    "User-Agent": DEFAULT_WEB_USER_AGENT,

    # ponytail: 当前 Argus 网关检查此头；若开始验证真实签名，改接页面 SDK。
    "x-tt-argus": "1",

    "sec-fetch-site": "same-origin",

    "sec-fetch-mode": "cors",

    "sec-fetch-dest": "empty",

    "sec-ch-ua-platform": "Windows",

    "sec-ch-ua-mobile": "?0",

    "sec-ch-ua": WEB_FINGERPRINT["sec_ch_ua"],

    "referer": "https://www.douyin.com/?recommend=1",

    "priority": "u=1, i",

    "pragma": "no-cache",

    "cache-control": "no-cache",

    "accept-language": "zh-CN,zh;q=0.9",

    "accept": "application/json, text/plain, */*",

    "dnt": "1",

}

def merge_web_params(

    params: Mapping[str, Any] | None,

    *,

    common_params: Mapping[str, Any] = COMMON_WEB_PARAMS,

    custom_overrides_common: bool,

    stringify_custom_values: bool,

    drop_none: bool,

) -> dict[str, Any]:

    custom_params: dict[str, Any] = {}

    for key, value in (params or {}).items():

        if value is None and drop_none:

            continue

        custom_params[key] = str(value) if stringify_custom_values else value

    if custom_overrides_common:

        merged = dict(common_params)

        merged.update(custom_params)

        return merged

    merged = dict(custom_params)

    merged.update(common_params)

    return merged

def merge_web_headers(

    headers: Mapping[str, Any] | None = None,

    *,

    common_headers: Mapping[str, Any] = BATCH_WEB_HEADERS,

    custom_overrides_common: bool,

    cookie: str | None = None,

    referer: str | None = None,

) -> dict[str, Any]:

    if custom_overrides_common:

        merged = dict(common_headers)

        merged.update(dict(headers or {}))

    else:

        merged = dict(headers or {})

        merged.update(common_headers)

    if referer is not None:

        merged["referer"] = referer

    if cookie:

        merged["cookie"] = cookie

    return merged

def apply_ms_token(params: dict[str, Any], ms_token: str) -> dict[str, Any]:

    params["msToken"] = ms_token

    return params

def apply_cookie_web_context(

    params: dict[str, Any],

    cookie_dict: Mapping[str, Any] | None,

    *,

    include_device_profile: bool = False,

    include_uifid: bool = False,

) -> dict[str, Any]:

    if not cookie_dict:

        return params

    if include_device_profile:

        params["screen_width"] = cookie_dict.get("dy_swidth", 1920)

        params["screen_height"] = cookie_dict.get("dy_sheight", 1080)

        params["cpu_core_num"] = cookie_dict.get("device_web_cpu_core", 16)

        params["device_memory"] = cookie_dict.get("device_web_memory_size", 8)

    s_v_web_id = cookie_dict.get("s_v_web_id")

    if s_v_web_id:

        params["verifyFp"] = s_v_web_id

        params["fp"] = s_v_web_id

    if include_uifid:

        uifid = cookie_dict.get("UIFID_TEMP")

        if uifid:

            params["uifid"] = uifid

    return params

def build_query(params: Mapping[str, Any]) -> str:

    return "&".join(f"{key}={urllib.parse.quote(str(value))}" for key, value in params.items())

def apply_a_bogus(

    params: dict[str, Any],

    headers: Mapping[str, Any],

    sign_js: Any,

    *,

    method: str = "sign_datail",

    on_error: Callable[[Exception], None] | None = None,

) -> str | None:

    if sign_js is None:

        return None

    try:

        a_bogus = sign_js.call(method, build_query(params), headers["User-Agent"])

        params["a_bogus"] = a_bogus

        return a_bogus

    except Exception as exc:

        if on_error is not None:

            on_error(exc)

        return None

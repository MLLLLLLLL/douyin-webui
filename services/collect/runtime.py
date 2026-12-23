# coding=utf-8
"""采集与直播运行时的初始化。

负责两件事：
1. 按运行时配置构造抖音主站 / 直播站的认证对象（``DouyinAuth``）；
2. 准备媒体与 Excel 的输出根目录。

认证对象是进程级单例（``dy_auth`` / ``dy_live_auth``），直播运行时与采集入口
都读取同一份——因此本模块必须只有一处，不要在别处缓存副本。

原位于 ``utils/common_util``：utils 是基础设施层，不应依赖 ``request_builder``，
故下沉到采集域，由上层（API 路由、CLI、转写适配器）引用。
"""

from __future__ import annotations

import os

from douyin_get.core.config import load_runtime_config

from utils.app_paths import get_runtime_root

dy_auth = None

dy_live_auth = None


def load_env():
    """按运行时配置重建主站与直播站认证对象，返回主站认证。"""
    global dy_auth, dy_live_auth

    config = load_runtime_config()

    from request_builder.auth import DouyinAuth

    dy_auth = DouyinAuth()
    dy_auth.perepare_auth(config.dy_cookies, "", "")

    dy_live_auth = DouyinAuth()
    dy_live_auth.perepare_auth(config.dy_live_cookies, "", "")

    return dy_auth


def init():
    """准备输出目录并加载认证，返回 (主站认证, 输出根目录映射)。"""
    runtime_root = get_runtime_root()
    media_base_path = str((runtime_root / "datas" / "media_datas").resolve())
    excel_base_path = str((runtime_root / "datas" / "excel_datas").resolve())

    for base_path in [media_base_path, excel_base_path]:
        if not os.path.exists(base_path):
            os.makedirs(base_path)

    cookies = load_env()
    base_path = {
        "media": media_base_path,
        "excel": excel_base_path,
    }
    return cookies, base_path

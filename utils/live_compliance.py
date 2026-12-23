# coding=utf-8
"""
直播监听数据合规工具。

直播间监听事件中会记录第三方观众昵称、弹幕等个人信息。本项目默认不改变
行为;当监控开启 privacy_mask(隐私脱敏)后,落盘日志中的昵称会被打码。

本模块只提供纯函数,不持有任何状态,便于单元测试与复用。
"""

from __future__ import annotations

import hashlib
import hmac


def mask_nickname(nick: str) -> str:
    """对昵称做保留首尾的打码。

    规则:
    - 空串原样返回
    - 1 个字符 -> "*"
    - 2 个字符 -> "**"
    - 3-4 个字符 -> 首字符 + 剩余全打码(如 张**)
    - 5 个及以上 -> 首字符 + 中间打码 + 尾字符(如 张***三)
    """
    if not nick:
        return nick
    length = len(nick)
    if length == 1:
        return "*"
    if length == 2:
        return "**"
    if length <= 4:
        return nick[0] + "*" * (length - 1)
    return nick[0] + "*" * (length - 2) + nick[-1]


def mask_nickname_optional(nick: str, enabled: bool) -> str:
    """开关门面:仅当 enabled 为真时才打码,否则原样返回。"""
    if not enabled:
        return nick
    return mask_nickname(nick)


def mask_identifier_optional(value: str, enabled: bool, salt: str = "") -> str:
    """在隐私模式下以不可逆摘要代替身份标识。

    摘要保留同一配置盐下的关联能力，不会把原始平台 ID 写入日志。
    """
    value = str(value or "")
    if not enabled or not value:
        return value
    key = (salt or "douyin-live-privacy").encode("utf-8")
    digest = hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"masked:{digest}"

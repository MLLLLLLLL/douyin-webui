# coding: utf-8
"""API Profile 出站 URL 校验：把 core 的安全规则映射为该领域的异常类型。

规则本体在 ``douyin_get.core.url_safety``（L0）——``utils.llm_insights``（L1）
与 ``services``（L2）都要用同一份规则，把它留在 services 会让 utils 反向依赖 services。
本模块只负责把拒绝翻译成 ``ProfileValidationError``，让 API 层统一按 Profile 校验失败返回 422。

调用点保持在本模块，语义不变：
- ``models.ApiProfile.normalized``：保存/读取 Profile 时的静态校验；
- ``adapters.discover_models``：实际发起 HTTP 请求前再校验一次（防 TOCTOU）；
- ``services.asr.providers.qwen_audio_flash`` / ``mimo_asr``：拼接云端识别地址时。

``utils.llm_insights.call_llm`` 直接使用 core 的规则，不经本模块——它的调用方
只关心请求失败，不关心 Profile 领域异常。
"""

from __future__ import annotations

from typing import Any

from douyin_get.core.url_safety import OutboundUrlError
from douyin_get.core.url_safety import validate_public_http_url as _validate_public

from .models import ProfileValidationError


def validate_public_http_url(url: Any, *, field_name: str = "Base URL") -> str:
    """校验出站 URL 必须为公网 http/https 地址，返回去尾部斜杠的规范化 URL。

    校验失败抛 ``ProfileValidationError``；它与 ``OutboundUrlError`` 同为 ``ValueError``，
    因此只捕获 ValueError 的调用方行为不变。
    """
    try:
        return _validate_public(url, field_name=field_name)
    except OutboundUrlError as exc:
        raise ProfileValidationError(str(exc)) from exc

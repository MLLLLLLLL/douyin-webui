# coding: utf-8
"""直播洞察的 LLM 端点解析。

从 API Profile 读取端点；兼容期内无可用 Profile 时回退到
``DOUYIN_LLM_BASE_URL`` / ``DOUYIN_LLM_API_KEY`` / ``DOUYIN_LLM_MODEL`` 三个环境变量。

放在 services 而不是 utils：解析需要读 API Profile 服务（L2），
而 ``utils.llm_insights``（L1）只承载调用 LLM 的纯逻辑。
把它留在 utils 会让底层反向依赖 services，分层随之失效。
"""

from __future__ import annotations

import os

from utils.llm_insights import LlmConfig


def get_llm_config(profile_id: str = "", model_id: str = "") -> LlmConfig | None:
    """按 Profile 读取配置；无可用 Profile 时回退环境变量，两者都没有则返回 None。"""
    from services.api_profiles import get_api_profile_service

    if profile_id or model_id:
        try:
            profile, model = get_api_profile_service().resolve("live_insight", profile_id, model_id)
            credentials = get_api_profile_service().credentials(profile.profile_id)
            api_key = credentials.get("api_key", "").strip()
            if not api_key:
                return None
            return LlmConfig(
                profile.base_url.rstrip("/"), api_key, model.model_id, profile.timeout_sec,
                profile.profile_id, model.label,
            )
        except Exception:
            # 指定了 Profile 却解析失败：不回退，避免悄悄用错端点
            return None
    try:
        profile, model = get_api_profile_service().resolve("live_insight")
        credentials = get_api_profile_service().credentials(profile.profile_id)
        api_key = credentials.get("api_key", "").strip()
        if api_key:
            return LlmConfig(
                profile.base_url.rstrip("/"), api_key, model.model_id, profile.timeout_sec,
                profile.profile_id, model.label,
            )
    except Exception:
        pass

    # 兼容旧 CLI/部署方式：三个变量齐备才视为已配置。
    base = os.getenv("DOUYIN_LLM_BASE_URL", "").strip().rstrip("/")
    key = os.getenv("DOUYIN_LLM_API_KEY", "").strip()
    model_name = os.getenv("DOUYIN_LLM_MODEL", "").strip()
    if not (base and key and model_name):
        return None
    try:
        timeout = float(os.getenv("DOUYIN_LLM_TIMEOUT_SEC", "45") or 45)
    except ValueError:
        timeout = 45.0
    return LlmConfig(base, key, model_name, timeout)

"""API Profile 预设注册表 —— 模型专用的一键配置模板。

预设固定 provider/协议/模型/能力；MiMo 可在官方计费端点之间切换，
选中对应引擎即固定走该模型的专属流程（如 mimo-v2.5-asr 的长音频分片转写），
与其他模型的流程互不干扰。

预设是通用机制：后续新增模型预设只需在 ``API_PRESETS`` 追加条目。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .models import ApiModel, ApiProfile, ProfileValidationError


MIMO_ASR_CONNECTIONS = {
    "pay_as_you_go": {
        "label": "按量付费",
        "base_url": "https://api.xiaomimimo.com/v1",
        "key_help_url": "https://platform.xiaomimimo.com/console/api-keys",
        "pricing_hint": "按音频时长计费 ¥0.5/小时",
    },
    **{
        f"token_plan_{region}": {
            "label": f"Token Plan · {label}",
            "base_url": f"https://token-plan-{region}.xiaomimimo.com/v1",
            "key_help_url": "https://platform.xiaomimimo.com/token-plan",
            "pricing_hint": "使用套餐 Credits；额度耗尽后停止，不自动切换按量付费",
        }
        for region, label in (("cn", "中国"), ("sgp", "新加坡"), ("ams", "欧洲"))
    },
}


def mimo_connection_id(base_url: str) -> str:
    """从已保存端点识别计费方式，旧预设自然对应按量付费。"""
    for connection_id, option in MIMO_ASR_CONNECTIONS.items():
        if option["base_url"] == base_url.rstrip("/"):
            return connection_id
    raise ProfileValidationError("MiMo 预设仅支持官方按量付费或 Token Plan 地址")


def validate_mimo_key(connection_id: str, key: str) -> None:
    if not key:
        raise ProfileValidationError("所选计费方式尚未保存 API Key，请先填写")
    is_plan_key = key.startswith(("tp-", "ttp-"))
    if connection_id.startswith("token_plan_") != is_plan_key:
        raise ProfileValidationError("API Key 与计费方式不匹配：Token Plan 请使用 tp- 或 ttp- 开头的专属 Key")


@dataclass(frozen=True)
class ApiPreset:
    """模型专用预设模板；MiMo 可在官方端点选项间切换。"""

    preset_id: str
    name: str
    description: str
    provider: str
    protocol: str
    base_url: str
    model_id: str
    model_display_name: str
    capabilities: tuple[str, ...]
    key_label: str = "API Key"
    key_help_url: str = ""
    pricing_hint: str = ""

    def to_dict(self) -> dict:
        return {
            "preset_id": self.preset_id,
            "name": self.name,
            "description": self.description,
            "provider": self.provider,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "model_id": self.model_id,
            "model_display_name": self.model_display_name,
            "capabilities": list(self.capabilities),
            "key_label": self.key_label,
            "key_help_url": self.key_help_url,
            "pricing_hint": self.pricing_hint,
        }


API_PRESETS: dict[str, ApiPreset] = {
    "mimo_asr": ApiPreset(
        preset_id="mimo_asr",
        name="MiMo-V2.5-ASR",
        description="小米 MiMo 语音识别：中英双语+方言，自动分片转写任意时长本地视频音频。",
        provider="openai_compatible",
        protocol="chat_completions",
        base_url="https://api.xiaomimimo.com/v1",
        model_id="mimo-v2.5-asr",
        model_display_name="MiMo-V2.5-ASR",
        capabilities=("transcribe_cloud", "live_transcribe_cloud"),
        key_label="MiMo API Key",
        key_help_url="https://platform.xiaomimimo.com/console/api-keys",
        pricing_hint="按音频时长计费 ¥0.5/小时（按量付费 Key，非 Token Plan）",
    ),
    "qwen_asr_flash": ApiPreset(
        preset_id="qwen_asr_flash",
        name="通义千问 qwen-audio-3.0-asr-flash",
        description="阿里云 DashScope 语音识别：中英及多语种，支持热词/上下文，自动分片转写任意时长音频，亦可用于直播云转写。",
        provider="dashscope",
        protocol="qwen_audio_sse",
        base_url="https://dashscope.aliyuncs.com",
        model_id="qwen-audio-3.0-asr-flash",
        model_display_name="qwen-audio-3.0-asr-flash",
        capabilities=("transcribe_cloud", "live_transcribe_cloud"),
        key_label="DashScope API Key",
        key_help_url="https://bailian.console.aliyun.com/?apiKey=1#/api-key",
        pricing_hint="按音频时长计费，以阿里云百炼模型定价页为准",
    ),
}


def get_preset(preset_id: str) -> ApiPreset | None:
    return API_PRESETS.get(str(preset_id or "").strip())


def build_profile_from_preset(preset: ApiPreset, *, profile_id: str = "") -> ApiProfile:
    """按预设模板生成锁定配置的 Profile（未 normalize 前不含凭证）。"""
    now = datetime.now(timezone.utc).isoformat()
    return ApiProfile(
        profile_id=profile_id or str(uuid.uuid4()),
        name=preset.name,
        provider=preset.provider,
        protocol=preset.protocol,
        base_url=preset.base_url,
        models=[
            ApiModel(
                preset.model_id,
                preset.model_display_name,
                "custom",
                True,
                list(preset.capabilities),
            )
        ],
        default_model_id=preset.model_id,
        capabilities=list(preset.capabilities),
        enabled=True,
        timeout_sec=600.0,
        preset_id=preset.preset_id,
        created_at=now,
        updated_at=now,
    )

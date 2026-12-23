"""API Profile 的稳定数据契约与校验。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

PROFILE_PROVIDERS = frozenset({"openai_compatible", "dashscope", "custom"})
PROFILE_PROTOCOLS = frozenset({"chat_completions", "qwen_audio_sse"})
PROFILE_CAPABILITIES = frozenset({"live_insight", "transcribe_cloud", "live_transcribe_cloud"})
MODEL_SOURCES = frozenset({"discovered", "custom", "migrated"})
_MODEL_ID_RE = re.compile(r"^[^\x00\r\n]{1,200}$")


class ProfileValidationError(ValueError):
    """客户端可修复的 Profile 配置错误。"""


@dataclass
class ApiModel:
    model_id: str
    display_name: str = ""
    source: str = "custom"
    enabled: bool = True
    capabilities: list[str] = field(default_factory=list)

    def normalized(self) -> "ApiModel":
        model_id = str(self.model_id or "").strip()
        display_name = str(self.display_name or "").strip()
        if not _MODEL_ID_RE.fullmatch(model_id):
            raise ProfileValidationError("模型 ID 不能为空，且不能包含换行或 NUL 字符")
        if self.source not in MODEL_SOURCES:
            raise ProfileValidationError(f"无效的模型来源: {self.source}")
        caps = sorted({str(item).strip() for item in self.capabilities if str(item).strip()})
        invalid = set(caps) - PROFILE_CAPABILITIES
        if invalid:
            raise ProfileValidationError(f"无效的模型能力: {', '.join(sorted(invalid))}")
        return ApiModel(model_id, display_name, self.source, bool(self.enabled), caps)

    def to_dict(self) -> dict[str, Any]:
        item = self.normalized()
        return {
            "model_id": item.model_id,
            "display_name": item.display_name,
            "source": item.source,
            "enabled": item.enabled,
            "capabilities": item.capabilities,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ApiModel":
        return cls(
            model_id=str(value.get("model_id", "")),
            display_name=str(value.get("display_name", "") or ""),
            source=str(value.get("source", "custom") or "custom"),
            enabled=bool(value.get("enabled", True)),
            capabilities=list(value.get("capabilities") or []),
        ).normalized()

    @property
    def label(self) -> str:
        return self.display_name or self.model_id


@dataclass
class ApiProfile:
    profile_id: str
    name: str
    provider: str
    protocol: str
    base_url: str = ""
    models: list[ApiModel] = field(default_factory=list)
    default_model_id: str = ""
    capabilities: list[str] = field(default_factory=list)
    enabled: bool = True
    timeout_sec: float = 45.0
    preset_id: str = ""
    """来源预设 ID（空串 = 用户手动创建；预设创建的 Profile 端点/协议/模型锁定）。"""
    created_at: str = ""
    updated_at: str = ""

    def normalized(self) -> "ApiProfile":
        name = str(self.name or "").strip()
        if not name or len(name) > 100:
            raise ProfileValidationError("API 名称不能为空且不能超过 100 个字符")
        if self.provider not in PROFILE_PROVIDERS:
            raise ProfileValidationError(f"无效的 API 提供商: {self.provider}")
        if self.protocol not in PROFILE_PROTOCOLS:
            raise ProfileValidationError(f"无效的 API 协议: {self.protocol}")
        base_url = str(self.base_url or "").strip().rstrip("/")
        if base_url:
            # 统一 SSRF 校验（拒绝 userinfo/非公网地址，域名做 DNS 核对）
            from .security import validate_public_http_url

            base_url = validate_public_http_url(base_url)
        caps = sorted({str(item).strip() for item in self.capabilities if str(item).strip()})
        invalid = set(caps) - PROFILE_CAPABILITIES
        if invalid:
            raise ProfileValidationError(f"无效的 Profile 能力: {', '.join(sorted(invalid))}")
        models: list[ApiModel] = []
        seen: set[str] = set()
        for raw in self.models:
            model = raw.normalized()
            if model.model_id in seen:
                raise ProfileValidationError(f"模型 ID 重复: {model.model_id}")
            if set(model.capabilities) - set(caps):
                raise ProfileValidationError(f"模型能力超出 Profile 能力: {model.model_id}")
            seen.add(model.model_id)
            models.append(model)
        default_model_id = str(self.default_model_id or "").strip()
        if default_model_id and default_model_id not in seen:
            raise ProfileValidationError("默认模型 ID 不属于当前 API 配置")
        if not any(item.enabled for item in models):
            raise ProfileValidationError("该协议至少需要一个已启用模型")
        timeout = float(self.timeout_sec or 45)
        if timeout < 1 or timeout > 600:
            raise ProfileValidationError("超时时间必须在 1 到 600 秒之间")
        return ApiProfile(
            profile_id=str(self.profile_id), name=name, provider=self.provider,
            protocol=self.protocol, base_url=base_url, models=models,
            default_model_id=default_model_id, capabilities=caps,
            enabled=bool(self.enabled), timeout_sec=timeout,
            preset_id=str(self.preset_id or "").strip(),
            created_at=self.created_at, updated_at=self.updated_at,
        )

    def to_dict(self) -> dict[str, Any]:
        item = self.normalized()
        return {
            "profile_id": item.profile_id,
            "name": item.name,
            "provider": item.provider,
            "protocol": item.protocol,
            "base_url": item.base_url,
            "models": [model.to_dict() for model in item.models],
            "default_model_id": item.default_model_id,
            "capabilities": item.capabilities,
            "enabled": item.enabled,
            "timeout_sec": item.timeout_sec,
            "preset_id": item.preset_id,
            "created_at": item.created_at,
            "updated_at": item.updated_at,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ApiProfile":
        return cls(
            profile_id=str(value.get("profile_id", "")),
            name=str(value.get("name", "")),
            provider=str(value.get("provider", "custom")),
            protocol=str(value.get("protocol", "chat_completions")),
            base_url=str(value.get("base_url", "") or ""),
            models=[ApiModel.from_dict(item) for item in (value.get("models") or [])],
            default_model_id=str(value.get("default_model_id", "") or ""),
            capabilities=list(value.get("capabilities") or []),
            enabled=bool(value.get("enabled", True)),
            timeout_sec=float(value.get("timeout_sec", 45) or 45),
            preset_id=str(value.get("preset_id", "") or ""),
            created_at=str(value.get("created_at", "") or ""),
            updated_at=str(value.get("updated_at", "") or ""),
        ).normalized()

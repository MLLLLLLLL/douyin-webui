"""API Profile 业务服务与迁移入口。"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from typing import Any

from .adapters import discover_models, test_connection
from .models import ApiModel, ApiProfile, ProfileValidationError
from .presets import (
    API_PRESETS, MIMO_ASR_CONNECTIONS, build_profile_from_preset, get_preset,
    mimo_connection_id, validate_mimo_key,
)
from .store import ApiProfileStore

_logger = logging.getLogger(__name__)

_SERVICE: "ApiProfileService | None" = None
_SERVICE_LOCK = threading.Lock()

MIGRATION_VERSION = 2
"""API Profile 存储迁移版本：1 = 环境变量导入；2 = 清理讯飞（iflytek_ws）配置。"""


class ApiProfileService:
    def __init__(self, store: ApiProfileStore | None = None):
        self.store = store or ApiProfileStore()
        self._migration_lock = threading.Lock()

    def _ensure_migrated(self) -> None:
        with self._migration_lock:
            metadata, _ = self.store.read()
            current = int(metadata.get("migration_version", 0) or 0)
            if current < MIGRATION_VERSION:
                # 每个版本步骤独立兜底：单条迁移失败已在 create_if_missing 内跳过，这里再兜底
                # 任何未预期异常，保证后续步骤照常执行且版本号一定写入；否则每次
                # list/get/resolve 都会重复迁移并再次失败（表现为配置子系统永久 422）。
                steps = (
                    (1, "环境变量导入", self._migrate_environment),
                    (2, "清理讯飞配置", self._migrate_v2_remove_iflytek),
                )
                for version, label, step in steps:
                    if current >= version:
                        continue
                    try:
                        step()
                    except Exception:
                        _logger.exception("API Profile 迁移 v%d（%s）出现未预期错误，已跳过", version, label)
                self.store.set_migration_version(MIGRATION_VERSION)
            # 预设模板升级（如 MiMo 补上 live_transcribe_cloud）后，已安装条目要自动对齐；
            # 不能只在「重填 Key」时补齐，否则直播模型目录会一直看不到旧安装。
            self._sync_installed_presets()

    @staticmethod
    def _preset_missing_capabilities(profile: ApiProfile, preset) -> bool:
        wanted = set(preset.capabilities)
        if wanted - set(profile.capabilities):
            return True
        return any(wanted - set(model.capabilities) for model in profile.models)

    def _apply_preset_template(self, existing: ApiProfile, preset, credentials: dict[str, str], *, base_url: str = "") -> ApiProfile:
        profile = build_profile_from_preset(preset, profile_id=existing.profile_id)
        if preset.preset_id == "mimo_asr":
            # 能力升级、重填 Key 都必须保留当前计费端点。
            profile.base_url = base_url or existing.base_url
        profile.created_at = existing.created_at or profile.created_at
        profile.enabled = existing.enabled
        self.store.upsert(profile, credentials)
        defaults = self.store.defaults()
        for capability in preset.capabilities:
            if not defaults.get(capability):
                self.store.set_default(capability, profile.profile_id, preset.model_id)
        return profile

    def _sync_installed_presets(self) -> None:
        """把已安装预设补齐到当前模板能力；已对齐的不写盘，也不要求重填 Key。"""
        for existing in self.store.list_profiles():
            if not existing.preset_id:
                continue
            preset = get_preset(existing.preset_id)
            if preset is None or not self._preset_missing_capabilities(existing, preset):
                continue
            credentials = self.store.get_credentials(existing.profile_id)
            try:
                self._apply_preset_template(existing, preset, credentials)
            except Exception:
                _logger.exception(
                    "同步预设 %s（%s）失败，已跳过", existing.preset_id, existing.profile_id
                )

    def _migrate_v2_remove_iflytek(self) -> None:
        """讯飞 ASR 已移除：删除存量讯飞 Profile、其凭证与指向它的默认路由。

        直播云转写此后由 DashScope qwen 音频（qwen_audio_sse）或 MiMo 预设承担，
        用户需在「配置 API」为其勾选「直播云转写」能力。
        """
        removed = self.store.purge_profiles(
            lambda row: row.get("protocol") == "iflytek_ws" or row.get("provider") == "iflytek"
        )
        if removed:
            import logging

            logging.getLogger(__name__).warning(
                "已移除 %d 条讯飞 ASR 配置（讯飞支持已下线，请改用 DashScope qwen 音频或 MiMo 预设）",
                len(removed),
            )

    def _migrate_environment(self) -> None:
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        existing = self.store.list_profiles()

        def create_if_missing(source: str, profile: ApiProfile, credentials: dict[str, str]) -> None:
            if any(item.name == profile.name for item in existing):
                return
            try:
                self.store.upsert(profile, credentials, is_new=True)
            except ValueError as exc:  # 含 ProfileValidationError
                # 典型场景：遗留 DOUYIN_LLM_BASE_URL 指向 127.0.0.1/内网，被 SSRF 校验拒绝。
                # 只记录来源与原因（不含凭证），跳过该条，其余条目继续迁移。
                _logger.warning("跳过环境变量迁移条目 %s：%s", source, exc)
                return
            existing.append(profile)
            for capability in profile.capabilities:
                self.store.set_default(capability, profile.profile_id, profile.default_model_id)

        llm_base = os.getenv("DOUYIN_LLM_BASE_URL", "").strip()
        llm_key = os.getenv("DOUYIN_LLM_API_KEY", "").strip()
        llm_model = os.getenv("DOUYIN_LLM_MODEL", "").strip()
        if llm_base and llm_key and llm_model:
            create_if_missing(
                "llm_env",
                ApiProfile(
                    profile_id=str(uuid.uuid4()), name="环境变量 LLM", provider="openai_compatible",
                    protocol="chat_completions", base_url=llm_base,
                    models=[ApiModel(llm_model, "", "migrated", True, ["live_insight"])],
                    default_model_id=llm_model, capabilities=["live_insight"], created_at=now, updated_at=now,
                ),
                {"api_key": llm_key},
            )

        qwen_key = os.getenv("ASR_QWEN_API_KEY", "").strip()
        if not qwen_key:
            try:
                from services.asr.qwen_api_key import get_qwen_api_key
                qwen_key = get_qwen_api_key().strip()
            except Exception:
                qwen_key = ""
        if qwen_key:
            qwen_model = "qwen-audio-3.0-asr-flash"
            create_if_missing(
                "qwen_env",
                ApiProfile(
                    profile_id=str(uuid.uuid4()), name="环境变量 qwen 音频", provider="dashscope",
                    protocol="qwen_audio_sse", base_url="https://dashscope.aliyuncs.com",
                    models=[ApiModel(qwen_model, "", "migrated", True, ["transcribe_cloud"])],
                    default_model_id=qwen_model, capabilities=["transcribe_cloud"], created_at=now, updated_at=now,
                ),
                {"api_key": qwen_key},
            )

    def list_profiles(self) -> list[dict[str, Any]]:
        self._ensure_migrated()
        defaults = self.store.defaults()
        result = []
        for profile in self.store.list_profiles():
            row = profile.to_dict()
            row["default_for"] = [cap for cap, value in defaults.items() if value.startswith(profile.profile_id + ":") or value == profile.profile_id]
            credentials = self.store.get_credentials(profile.profile_id)
            row["credential_status"] = {key: bool(value) for key, value in credentials.items()}
            result.append(row)
        return result

    def get(self, profile_id: str) -> ApiProfile:
        self._ensure_migrated()
        profile = self.store.get_profile(profile_id)
        if profile is None:
            raise ProfileValidationError("API 配置不存在")
        return profile

    def credentials(self, profile_id: str) -> dict[str, str]:
        self.get(profile_id)
        return self.store.get_credentials(profile_id)

    @staticmethod
    def _validate_runtime_config(profile: ApiProfile, credentials: dict[str, str]) -> None:
        if profile.protocol in {"chat_completions", "qwen_audio_sse"}:
            if not profile.base_url:
                raise ProfileValidationError("API URL 不能为空")
            if not credentials.get("api_key", "").strip():
                raise ProfileValidationError("API Key 不能为空")

    def resolve(self, capability: str, profile_id: str = "", model_id: str = "") -> tuple[ApiProfile, ApiModel]:
        self._ensure_migrated()
        if profile_id:
            profile = self.get(profile_id)
        else:
            marker = self.store.defaults().get(capability, "")
            default_profile_id, _, default_model_id = marker.partition(":")
            profile = self.store.get_profile(default_profile_id) if default_profile_id else None
            if profile is None:
                profile = next((item for item in self.store.list_profiles() if item.enabled and capability in item.capabilities), None)
            if profile is None:
                raise ProfileValidationError(f"未配置能力为 {capability} 的 API")
            if not model_id:
                model_id = default_model_id or profile.default_model_id
        if not profile.enabled or capability not in profile.capabilities:
            raise ProfileValidationError("API 配置未启用或未绑定所需能力")
        selected = next((item for item in profile.models if item.model_id == model_id and item.enabled), None)
        if model_id and selected is None:
            raise ProfileValidationError("所选模型不存在或未启用")
        if selected is None:
            selected = next((item for item in profile.models if item.enabled), None)
        if selected is None:
            raise ProfileValidationError("API 配置没有可用模型")
        return profile, selected

    def create(self, data: dict[str, Any], credentials: dict[str, str]) -> dict[str, Any]:
        profile = ApiProfile(
            profile_id=str(uuid.uuid4()), name=data.get("name", ""), provider=data.get("provider", "custom"),
            protocol=data.get("protocol", "chat_completions"), base_url=data.get("base_url", ""),
            models=[ApiModel.from_dict(item) for item in data.get("models", [])],
            default_model_id=data.get("default_model_id", ""), capabilities=list(data.get("capabilities") or []),
            enabled=bool(data.get("enabled", True)), timeout_sec=float(data.get("timeout_sec", 45) or 45),
        ).normalized()
        self._validate_runtime_config(profile, credentials)
        return self.store.upsert(profile, credentials, is_new=True).to_dict()

    def update(self, profile_id: str, data: dict[str, Any], credentials: dict[str, str] | None = None) -> dict[str, Any]:
        current = self.get(profile_id)
        if current.preset_id:
            # 预设 Profile 锁定：端点/协议/模型/名称不可改，仅允许启停与更新凭证
            data = {"enabled": data.get("enabled", current.enabled)}
        merged = current.to_dict()
        merged.update({key: value for key, value in data.items() if value is not None})
        merged["profile_id"] = profile_id
        updated = ApiProfile.from_dict(merged)
        saved_credentials = credentials if credentials is not None else self.store.get_credentials(profile_id)
        if current.preset_id == "mimo_asr" and credentials is not None:
            connection_id = mimo_connection_id(current.base_url)
            key = str(credentials.get("api_key", "")).strip()
            validate_mimo_key(connection_id, key)
            saved_credentials = self.store.get_credentials(profile_id)
            saved_credentials.update({"api_key": key, f"api_key_{connection_id}": key})
        self._validate_runtime_config(updated, saved_credentials)
        return self.store.upsert(updated, saved_credentials).to_dict()

    def delete(self, profile_id: str) -> None:
        self.get(profile_id)
        self.store.delete(profile_id)
        # 删除（含预设卸载）后立即失效转写引擎能力缓存，避免芯片状态残留
        from services.transcribe.engine_factory import invalidate_capabilities_cache

        invalidate_capabilities_cache()

    def add_model(self, profile_id: str, data: dict[str, Any]) -> dict[str, Any]:
        profile = self.get(profile_id)
        if profile.preset_id:
            raise ProfileValidationError("预设配置的模型固定，不支持增删改模型")
        model = ApiModel.from_dict(data)
        if any(item.model_id == model.model_id for item in profile.models):
            raise ProfileValidationError("模型 ID 已存在")
        profile.models.append(model)
        if not profile.default_model_id:
            profile.default_model_id = model.model_id
        return self.update(profile_id, profile.to_dict(), self.store.get_credentials(profile_id))

    def update_model(self, profile_id: str, model_id: str, data: dict[str, Any]) -> dict[str, Any]:
        profile = self.get(profile_id)
        if profile.preset_id:
            raise ProfileValidationError("预设配置的模型固定，不支持增删改模型")
        target = next((item for item in profile.models if item.model_id == model_id), None)
        if target is None:
            raise ProfileValidationError("模型不存在")
        replacement = ApiModel.from_dict({**target.to_dict(), **data})
        if replacement.model_id != model_id and any(item.model_id == replacement.model_id for item in profile.models):
            raise ProfileValidationError("模型 ID 已存在")
        profile.models[profile.models.index(target)] = replacement
        if profile.default_model_id == model_id:
            profile.default_model_id = replacement.model_id
        return self.update(profile_id, profile.to_dict(), self.store.get_credentials(profile_id))

    def delete_model(self, profile_id: str, model_id: str) -> dict[str, Any]:
        profile = self.get(profile_id)
        if profile.preset_id:
            raise ProfileValidationError("预设配置的模型固定，不支持增删改模型")
        if not any(item.model_id == model_id for item in profile.models):
            raise ProfileValidationError("模型不存在")
        profile.models = [item for item in profile.models if item.model_id != model_id]
        if profile.default_model_id == model_id:
            profile.default_model_id = profile.models[0].model_id if profile.models else ""
        return self.update(profile_id, profile.to_dict(), self.store.get_credentials(profile_id))

    def set_default(self, profile_id: str, capability: str, model_id: str = "") -> None:
        profile = self.get(profile_id)
        if capability not in profile.capabilities:
            raise ProfileValidationError("API 配置未绑定该能力")
        if model_id and not any(item.model_id == model_id and item.enabled for item in profile.models):
            raise ProfileValidationError("默认模型不存在或未启用")
        self.store.set_default(capability, profile_id, model_id)
        if model_id and profile.default_model_id != model_id:
            profile.default_model_id = model_id
            self.store.upsert(profile, self.store.get_credentials(profile_id))

    def discover(self, draft: dict[str, Any]) -> list[dict[str, Any]]:
        if draft.get("profile_id"):
            profile = self.get(str(draft["profile_id"]))
            if profile.preset_id:
                # 预设 Profile 模型固定：直接返回模板模型，不发起 /models 发现请求
                preset = get_preset(profile.preset_id)
                if preset is not None:
                    return [ApiModel(
                        preset.model_id, preset.model_display_name, "custom", True,
                        list(preset.capabilities),
                    ).to_dict()]
            draft = {"protocol": profile.protocol, "base_url": profile.base_url, "credentials": self.credentials(profile.profile_id)}
        return [item.to_dict() for item in discover_models(draft)]

    def test(self, profile_id: str, model_id: str = "") -> dict[str, Any]:
        profile = self.get(profile_id)
        payload = profile.to_dict()
        payload["credentials"] = self.credentials(profile_id)
        return test_connection(payload, model_id)

    def model_options(self, capability: str) -> list[dict[str, Any]]:
        self._ensure_migrated()
        options: list[dict[str, Any]] = []
        for profile in self.store.list_profiles():
            if not profile.enabled:
                continue
            name = profile.name
            if profile.preset_id == "mimo_asr":
                name += " · " + MIMO_ASR_CONNECTIONS[mimo_connection_id(profile.base_url)]["label"]
            for model in profile.models:
                if not model.enabled or capability not in profile.capabilities or (model.capabilities and capability not in model.capabilities):
                    continue
                options.append({
                    "kind": "profile", "profile_id": profile.profile_id, "model_id": model.model_id,
                    "label": f"{name} / {model.label}", "display_name": model.display_name,
                    "provider": profile.provider, "capability": capability,
                })
        return options

    # ── 预设（模型专用一键配置）────────────────────────

    def list_presets(self) -> list[dict[str, Any]]:
        """返回预设列表及安装状态（不含任何凭证内容）。"""
        self._ensure_migrated()
        profiles = self.store.list_profiles()
        result: list[dict[str, Any]] = []
        for preset in API_PRESETS.values():
            installed = next((p for p in profiles if p.preset_id == preset.preset_id), None)
            credentials = self.store.get_credentials(installed.profile_id) if installed else {}
            key_configured = bool(credentials.get("api_key", "").strip())
            connection = {}
            if preset.preset_id == "mimo_asr":
                active = mimo_connection_id(installed.base_url if installed else preset.base_url)
                connection = {
                    **MIMO_ASR_CONNECTIONS[active],
                    "connection_id": active,
                    "connection_options": [
                        {"id": cid, **option, "key_configured": bool(
                            credentials.get(f"api_key_{cid}") or (cid == active and key_configured)
                        )}
                        for cid, option in MIMO_ASR_CONNECTIONS.items()
                    ],
                }
            result.append({
                **preset.to_dict(),
                **connection,
                "installed": installed is not None,
                "profile_id": installed.profile_id if installed else "",
                "enabled": bool(installed.enabled) if installed else False,
                "key_configured": key_configured,
            })
        return result

    def find_preset_profile(self, preset_id: str) -> ApiProfile | None:
        """返回指定预设已安装的 Profile（未安装返回 None）。"""
        self._ensure_migrated()
        return next(
            (p for p in self.store.list_profiles() if p.preset_id == str(preset_id or "").strip()),
            None,
        )

    def create_from_preset(self, preset_id: str, api_key: str = "", connection_id: str = "") -> dict[str, Any]:
        """创建/更新预设；MiMo 切换官方端点并分别保留各端点凭证。"""
        from services.transcribe.engine_factory import invalidate_capabilities_cache

        preset = get_preset(preset_id)
        if preset is None:
            raise ProfileValidationError(f"未知预设: {preset_id}")
        existing = self.find_preset_profile(preset.preset_id)
        key = str(api_key or "").strip()
        base_url = preset.base_url
        credentials = {"api_key": key}
        if preset_id == "mimo_asr":
            active = mimo_connection_id(existing.base_url if existing else preset.base_url)
            selected = str(connection_id or active).strip()
            if selected not in MIMO_ASR_CONNECTIONS:
                raise ProfileValidationError("无效的 MiMo 计费方式或区域")
            credentials = self.store.get_credentials(existing.profile_id) if existing else {}
            # 兼容只含 api_key 的旧配置，并避免切换端点时复用错误的 Key。
            if credentials.get("api_key"):
                credentials[f"api_key_{active}"] = credentials["api_key"]
            key = key or credentials.get(f"api_key_{selected}", "")
            validate_mimo_key(selected, key)
            credentials.update({"api_key": key, f"api_key_{selected}": key})
            base_url = MIMO_ASR_CONNECTIONS[selected]["base_url"]
        elif connection_id:
            raise ProfileValidationError("该预设不支持切换计费方式")
        elif not key:
            raise ProfileValidationError(f"{preset.key_label} 不能为空")

        if existing is not None:
            # 重装（更新 Key）按最新预设模板重建；能力补齐也走同一路径
            profile = self._apply_preset_template(existing, preset, credentials, base_url=base_url)
            created = False
        else:
            profile = build_profile_from_preset(preset)
            profile.base_url = base_url
            self.store.upsert(profile, credentials, is_new=True)
            for capability in preset.capabilities:
                self.store.set_default(capability, profile.profile_id, preset.model_id)
            created = True
        invalidate_capabilities_cache()
        return {
            "preset_id": preset.preset_id,
            "profile_id": profile.profile_id,
            "model_id": preset.model_id,
            "created": created,
        }

    def save_qwen_key_legacy(self, api_key: str) -> dict[str, Any]:
        """旧 qwen Key 接口过渡：写旧密钥文件并同步到迁移用 qwen Profile。

        迁移期内保留旧文件机制（环境变量迁移仍读取该文件，存量任务兼容），
        同时把最新 Key 落到 Profile 存储，供统一模型目录直接使用。
        仅更新迁移来源的 Profile（名称「环境变量 qwen 音频」），不覆盖
        用户在配置页手动保存的其他 qwen Profile。
        """
        from services.asr.qwen_api_key import set_qwen_api_key
        from services.transcribe.engine_factory import invalidate_capabilities_cache

        set_qwen_api_key(api_key)
        invalidate_capabilities_cache()
        self._ensure_migrated()
        qwen_model = "qwen-audio-3.0-asr-flash"
        profile = next(
            (item for item in self.store.list_profiles()
             if item.protocol == "qwen_audio_sse" and item.name == "环境变量 qwen 音频"),
            None,
        )
        if profile is None:
            from datetime import datetime, timezone

            now = datetime.now(timezone.utc).isoformat()
            profile = ApiProfile(
                profile_id=str(uuid.uuid4()), name="环境变量 qwen 音频", provider="dashscope",
                protocol="qwen_audio_sse", base_url="https://dashscope.aliyuncs.com",
                models=[ApiModel(qwen_model, "", "migrated", True, ["transcribe_cloud"])],
                default_model_id=qwen_model, capabilities=["transcribe_cloud"],
                created_at=now, updated_at=now,
            )
            self.store.upsert(profile, {"api_key": api_key}, is_new=True)
            self.store.set_default("transcribe_cloud", profile.profile_id, qwen_model)
        else:
            data = profile.to_dict()
            if not any(item.model_id == qwen_model for item in profile.models):
                data["models"].append(ApiModel(qwen_model, "", "migrated", True, ["transcribe_cloud"]).to_dict())
            if not data["default_model_id"]:
                data["default_model_id"] = qwen_model
            if "transcribe_cloud" not in data["capabilities"]:
                data["capabilities"].append("transcribe_cloud")
            self.store.upsert(ApiProfile.from_dict(data), {"api_key": api_key})
        return {"migrated": True, "profile_id": profile.profile_id}


def get_api_profile_service() -> ApiProfileService:
    global _SERVICE
    if _SERVICE is None:
        with _SERVICE_LOCK:
            if _SERVICE is None:
                _SERVICE = ApiProfileService()
    return _SERVICE

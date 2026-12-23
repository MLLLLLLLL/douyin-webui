"""第三方 API 的模型发现与连通性适配器。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit


class AdapterError(RuntimeError):
    def __init__(self, message: str, code: str = "provider_error"):
        super().__init__(message)
        self.code = code


@dataclass
class DiscoveredModel:
    model_id: str
    display_name: str = ""
    capabilities: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "display_name": self.display_name,
            "capabilities": list(self.capabilities or []),
        }


def _openai_models_url(base_url: str) -> str:
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        raise AdapterError("Base URL 不能为空", "invalid_base_url")
    # 统一 SSRF 校验（拒绝 userinfo/内网环回等非公网地址）
    from .models import ProfileValidationError
    from .security import validate_public_http_url

    try:
        raw = validate_public_http_url(raw)
    except ProfileValidationError as exc:
        raise AdapterError(str(exc), "invalid_base_url") from exc
    parsed = urlsplit(raw)
    path = parsed.path.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    return urlunsplit((parsed.scheme, parsed.netloc, path + "/models", "", ""))


def discover_models(draft: dict[str, Any]) -> list[DiscoveredModel]:
    """只实现无副作用的 OpenAI 兼容 /models 发现，其他协议走手动模型。"""
    protocol = str(draft.get("protocol", "chat_completions"))
    if protocol != "chat_completions":
        raise AdapterError("当前协议不支持通用模型发现，请手动添加模型 ID", "discovery_unsupported")
    url = _openai_models_url(str(draft.get("base_url", "")))
    key = str((draft.get("credentials") or {}).get("api_key", "")).strip()
    if not key:
        raise AdapterError("API Key 不能为空", "missing_credentials")
    import requests

    # 实际发请求前再次校验（防 DNS rebinding / TOCTOU 的第二道检查）
    from .models import ProfileValidationError
    from .security import validate_public_http_url

    try:
        validate_public_http_url(url)
    except ProfileValidationError as exc:
        raise AdapterError(str(exc), "invalid_base_url") from exc

    try:
        response = requests.get(
            url,
            headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
            timeout=(5, 20),
            allow_redirects=False,
        )
        if response.is_redirect or response.is_permanent_redirect:
            raise AdapterError("模型接口不允许重定向，请填写最终公网地址", "redirect_not_allowed")
        response.raise_for_status()
        payload = response.json()
    except requests.Timeout as exc:
        raise AdapterError("获取模型超时", "provider_timeout") from exc
    except requests.RequestException as exc:
        raise AdapterError("获取模型失败，请检查 URL、凭证和网络", "provider_request_failed") from exc
    except ValueError as exc:
        raise AdapterError("模型接口返回的不是有效 JSON", "provider_invalid_response") from exc

    raw_items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        raise AdapterError("模型接口缺少 data 列表", "provider_invalid_response")
    result: list[DiscoveredModel] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or item.get("model") or "").strip()
        if not model_id or model_id in seen or len(model_id) > 200:
            continue
        seen.add(model_id)
        result.append(DiscoveredModel(model_id, str(item.get("name") or "").strip()))
    return result


def test_connection(profile: dict[str, Any], model_id: str = "") -> dict[str, Any]:
    protocol = str(profile.get("protocol", ""))
    if protocol == "chat_completions":
        models = discover_models({"protocol": protocol, "base_url": profile.get("base_url"), "credentials": profile.get("credentials")})
        selected = model_id or (models[0].model_id if models else "")
        return {"ok": bool(selected), "model_id": selected, "message": "模型接口可用" if selected else "未发现可用模型"}
    return {"ok": False, "code": "test_requires_provider_sample", "message": "该协议需要专用音频样本测试，请先保存模型后从业务页验证"}

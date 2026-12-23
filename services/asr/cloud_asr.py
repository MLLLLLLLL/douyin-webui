"""云端 ASR 引擎 — 按 API Profile 协议路由到直播分片 provider。

- ``qwen_audio_sse``（阿里云 DashScope）→ :class:`QwenLiveProvider`
- ``chat_completions`` + MiMo 预设（``preset_id == "mimo_asr"``）→ :class:`MimoLiveProvider`

两者都是"分片级同步转写"：直播管线每 20 秒产出一个 WAV 分片，provider 逐片
Base64 直传云端同步识别；下播导出实时文字结果并清理临时音频。
"""


from .base import ChunkInfo, TranscriptSegment
from .config import ASRConfig

LIVE_CLOUD_UNSUPPORTED_MESSAGE = (
    "所选 API 不支持直播转写协议：直播云转写仅支持 DashScope qwen 音频（qwen_audio_sse）或 MiMo 预设"
)


def supports_live_cloud(profile) -> bool:
    """判断 API Profile 是否可用于直播云转写（与 :class:`CloudASREngine` 路由规则一致）。"""
    if profile.protocol == "qwen_audio_sse":
        return True
    return profile.protocol == "chat_completions" and profile.preset_id == "mimo_asr"


class CloudASREngine:
    """云端 ASR 引擎路由（直播分片粗转）。"""

    name = "cloud"

    def __init__(self, cfg: ASRConfig):
        self.cfg = cfg
        self._provider = None

    def prepare(self) -> None:
        """立即解析 provider；配置缺失/协议不支持/凭证缺失时抛出，供调用方快速失败。"""
        self._get_provider()

    def _get_provider(self):
        if self._provider is not None:
            return self._provider
        from services.api_profiles import get_api_profile_service

        service = get_api_profile_service()
        # profile_id 为空时按「直播云转写」默认路由解析；无可用配置抛 ProfileValidationError
        profile, model = service.resolve(
            "live_transcribe_cloud", self.cfg.api_profile_id or "", self.cfg.api_model_id or ""
        )
        api_key = service.credentials(profile.profile_id).get("api_key", "")
        if profile.protocol == "qwen_audio_sse":
            from .providers.qwen_audio_flash import QwenLiveProvider

            self.cfg.cloud_provider = "qwen"
            self._provider = QwenLiveProvider(
                api_key=api_key,
                model_id=model.model_id or "qwen-audio-3.0-asr-flash",
                base_url=profile.base_url,
            )
        elif supports_live_cloud(profile):
            from .providers.mimo_asr import MimoLiveProvider

            self.cfg.cloud_provider = "mimo"
            self._provider = MimoLiveProvider(
                api_key=api_key,
                model_id=model.model_id or "mimo-v2.5-asr",
                base_url=profile.base_url,
            )
        else:
            raise ValueError(LIVE_CLOUD_UNSUPPORTED_MESSAGE)
        self._provider.live_request_budget = self.cfg.cloud_request_budget
        return self._provider

    def transcribe_chunk(self, chunk: ChunkInfo) -> list[TranscriptSegment]:
        # Let the pipeline distinguish failures from valid silence and notify the UI.
        return self._get_provider().transcribe_chunk(chunk)

    def transcribe_file(self, wav_path: str, high_precision: bool = True):
        """云端不支持下播精转，返回空迭代器"""
        return iter([])

    def close(self) -> None:
        if self._provider:
            self._provider.close()

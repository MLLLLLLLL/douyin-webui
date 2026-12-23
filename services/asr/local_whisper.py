"""本地 Whisper 转写引擎 — 封装 faster-whisper"""

import os
from typing import Iterator

from loguru import logger

from .base import ChunkInfo, TranscriptSegment
from .config import ASRConfig


# ── 模型别名兜底：确保 large-v3-turbo 在不同 faster-whisper 版本下都能解析 ──
_MODEL_ALIASES = {"large-v3-turbo": "Systran/faster-whisper-turbo"}

# ── 模型名 → HuggingFace 缓存子目录映射（用于预下载检测） ──
_MODEL_CACHE_MAP = {
    "tiny": "models--Systran--faster-whisper-tiny",
    "base": "models--Systran--faster-whisper-base",
    "small": "models--Systran--faster-whisper-small",
    "medium": "models--Systran--faster-whisper-medium",
    "large-v3": "models--Systran--faster-whisper-large-v3",
    "large-v3-turbo": "models--Systran--faster-whisper-turbo",
    "turbo": "models--Systran--faster-whisper-turbo",
}


def is_model_cached(model_name: str, models_dir: str = "datas/asr_models") -> bool:
    """检查指定模型是否已完整下载到本地缓存。"""
    cache_dir = _MODEL_CACHE_MAP.get(model_name)
    if not cache_dir:
        return False
    target = os.path.join(os.path.abspath(models_dir), cache_dir)
    if not os.path.isdir(target):
        return False
    # 检查 blobs 目录下是否有已完成的文件（排除 .incomplete 和 .lock）
    blobs_dir = os.path.join(target, "blobs")
    if not os.path.isdir(blobs_dir):
        return False
    try:
        for entry in os.listdir(blobs_dir):
            if entry.endswith((".incomplete", ".lock")):
                continue
            fp = os.path.join(blobs_dir, entry)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                return True
    except OSError:
        pass
    return False


def preload_model(
    model_name: str,
    models_dir: str = "datas/asr_models",
    device: str = "cpu",
) -> bool:
    """预下载 Whisper 模型到本地缓存。已缓存则跳过，成功返回 True。"""
    if is_model_cached(model_name, models_dir):
        logger.info(f"[ASR] 模型已缓存，跳过下载: {model_name}")
        return True

    resolved = _MODEL_ALIASES.get(model_name, model_name)
    model_dir = os.path.abspath(models_dir)
    os.makedirs(model_dir, exist_ok=True)

    logger.info(f"[ASR] 开始预下载模型: {resolved} → {model_dir}")
    try:
        from faster_whisper import WhisperModel

        # 使用 CPU + int8 以最小资源占用完成下载
        model = WhisperModel(
            resolved,
            device=device,
            compute_type="int8",
            download_root=model_dir,
        )
        del model
        logger.info(f"[ASR] 模型预下载完成: {resolved}")
        return True
    except ImportError:
        logger.error("[ASR] faster-whisper 未安装，无法预下载模型")
        return False
    except Exception as e:
        logger.warning(f"[ASR] 模型预下载失败 ({model_name}): {e}")
        return False


def _probe_cuda() -> bool:
    """探测当前机器是否可用 CUDA（nvcuda 动态库是否存在）。"""
    try:
        import ctypes
        import ctypes.util
        return ctypes.util.find_library("nvcuda") is not None
    except Exception:
        return False


def effective_whisper_model(cfg, requested_model=None, device=None) -> str:
    """计算实际将加载的精转 whisper 模型名（缓存校验与加载共用，保证二者一致）。

    优先级：显式指定 ``requested_model`` > ``cfg.whisper_model_final``；
    均未配置时自动选型：CUDA → ``large-v3``，CPU → ``medium``（V2 §9.2）。
    ``device`` 为 None 时按 ``cfg.whisper_device`` 判定（auto 探测 CUDA 可用性）。
    """
    if requested_model:
        return requested_model
    if cfg.whisper_model_final:
        return cfg.whisper_model_final
    if device is None:
        device = cfg.whisper_device
        if device == "auto":
            device = "cuda" if _probe_cuda() else "cpu"
    return "large-v3" if device == "cuda" else "medium"


class LocalWhisperEngine:
    """基于 faster-whisper 的本地转写引擎"""

    name = "local_whisper"

    def __init__(self, cfg: ASRConfig, precision: str = "rough"):
        """
        :param cfg: ASR 配置
        :param precision: rough=快速粗转 / final=高精度精转
        """
        self.cfg = cfg
        self.precision = precision
        self._model = None

    def _load_model(self):
        """延迟加载模型"""
        if self._model is not None:
            return
        try:
            from faster_whisper import WhisperModel

            device = self.cfg.whisper_device
            if device == "auto":
                device = "cuda" if self._probe_cuda() else "cpu"

            compute_type = self.cfg.whisper_compute_type
            if compute_type == "auto":
                compute_type = "float16" if device == "cuda" else "int8"

            # 模型选择：精转优先 cfg.whisper_model_final，其次自动选型（CUDA→large-v3）
            # 与 engine_factory 缓存校验共用 effective_whisper_model，保证二者一致
            if self.precision == "final":
                model_size = effective_whisper_model(self.cfg, device=device)
            else:
                model_size = self.cfg.whisper_model
            model_size = _MODEL_ALIASES.get(model_size, model_size)

            model_dir = os.path.abspath(self.cfg.models_dir)
            os.makedirs(model_dir, exist_ok=True)

            # turbo 版本守卫：ctranslate2 < 4.4 不支持
            if "turbo" in model_size:
                try:
                    import ctranslate2
                    _ct2_ver = ctranslate2.__version__
                    _ct2_tuple = tuple(int(x) for x in str(_ct2_ver).split(".")[:2])
                    if _ct2_tuple < (4, 4):
                        raise RuntimeError(
                            f"large-v3-turbo 需要 ctranslate2>=4.4，当前 {_ct2_ver}。"
                            f"请执行: pip install --upgrade ctranslate2"
                        )
                except ImportError:
                    pass

            self._model = WhisperModel(
                model_size,
                device=device,
                compute_type=compute_type,
                download_root=model_dir,
            )
            logger.info(f"[ASR] Whisper 模型加载完成: {model_size} on {device}")
            if "turbo" in model_size and device == "cpu":
                logger.warning("[ASR] large-v3-turbo 在 CPU 上速度很慢，建议使用 GPU 或更小模型")
        except ImportError:
            logger.error("[ASR] faster-whisper 未安装，请执行 pip install faster-whisper")
            raise
        except Exception as e:
            logger.error(f"[ASR] Whisper 模型加载失败: {e}")
            raise

    def _probe_cuda(self) -> bool:
        return _probe_cuda()

    def transcribe_chunk(self, chunk: ChunkInfo) -> list[TranscriptSegment]:
        """实时粗转：输入分片，输出段内相对时间戳的句子列表"""
        self._load_model()
        segments = []
        try:
            # 使用 VAD 过滤静音，beam_size=1 加快速度
            result, _ = self._model.transcribe(
                chunk.path,
                beam_size=1,
                vad_filter=True,
                language="zh",
            )
            for seg in result:
                segments.append(TranscriptSegment(
                    start=seg.start,
                    end=seg.end,
                    text=seg.text.strip(),
                    confidence=seg.avg_logprob if hasattr(seg, 'avg_logprob') else 0.0,
                ))
        except Exception as e:
            logger.warning(f"[ASR] 分片 {chunk.index} 转写失败: {e}")
            raise
        return segments

    def transcribe_file(
        self,
        wav_path: str,
        high_precision: bool = True,
        *,
        cancel_event=None,
    ) -> Iterator[TranscriptSegment]:
        """整段转写（精转），时间为相对文件起点的全局秒。"""
        self._load_model()
        if cancel_event is not None and cancel_event.is_set():
            return
        beam = 5 if high_precision else 1
        result, _ = self._model.transcribe(
            wav_path,
            beam_size=beam,
            word_timestamps=high_precision,
            vad_filter=True,
            language="zh",
        )
        for seg in result:
            if cancel_event is not None and cancel_event.is_set():
                return
            yield TranscriptSegment(
                start=seg.start,
                end=seg.end,
                text=seg.text.strip(),
                confidence=seg.avg_logprob if hasattr(seg, 'avg_logprob') else 0.0,
            )

    def close(self) -> None:
        self._model = None
        logger.info("[ASR] Whisper 引擎已关闭")

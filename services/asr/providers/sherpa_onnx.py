# coding: utf-8
"""sherpa-onnx 本地中文 ASR 引擎（纯 onnxruntime，CPU 离线）。

- 粗转/精转统一使用 SenseVoice 离线模型 + silero-VAD 切句，
  输出契约与 LocalWhisperEngine 完全一致（分片内相对秒 / 文件全局秒）；
- 可选流式粗转（streaming paraformer），由 cfg.sherpa_streaming 开启，默认关闭。
"""

from __future__ import annotations

import os
import re
from typing import Iterator, Optional

from loguru import logger

from ..base import ChunkInfo, TranscriptSegment
from ..config import ASRConfig

# ── 模型目录约定（相对 sherpa 模型根目录，默认 datas/asr_models/sherpa/） ──
SENSE_VOICE_DIRNAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
PARAFORMER_DIRNAME = "sherpa-onnx-streaming-paraformer-bilingual-zh-en"
SILERO_VAD_FILENAME = "silero_vad.onnx"

_SAMPLE_RATE = 16000
# SenseVoice 结果中可能残留 <|zh|><|Speech|> 等元信息标签，防御性剔除
_TAG_RE = re.compile(r"<\|[^|]+\|>")
# 精转按窗口处理整段录音，避免长音频一次性占内存
_FINAL_WINDOW_SECONDS = 300


def sherpa_model_root(cfg: ASRConfig) -> str:
    """sherpa 模型根目录：配置优先，缺省 <models_dir>/sherpa。"""
    return os.path.abspath(cfg.sherpa_model_root or os.path.join(cfg.models_dir, "sherpa"))


def is_sherpa_ready(cfg: ASRConfig) -> bool:
    """检查 SenseVoice + VAD 模型文件是否齐备（精转/粗转的最低要求）。"""
    root = sherpa_model_root(cfg)
    sv_dir = os.path.join(root, SENSE_VOICE_DIRNAME)
    model_ok = any(
        os.path.isfile(os.path.join(sv_dir, name))
        for name in ("model.int8.onnx", "model.onnx")
    )
    return (
        model_ok
        and os.path.isfile(os.path.join(sv_dir, "tokens.txt"))
        and os.path.isfile(os.path.join(root, SILERO_VAD_FILENAME))
    )


def is_sherpa_streaming_ready(cfg: ASRConfig) -> bool:
    """检查 streaming paraformer 流式粗转模型是否齐备。"""
    root = sherpa_model_root(cfg)
    pf_dir = os.path.join(root, PARAFORMER_DIRNAME)
    return (
        os.path.isfile(os.path.join(pf_dir, "tokens.txt"))
        and any(
            os.path.isfile(os.path.join(pf_dir, name))
            for name in ("encoder.int8.onnx", "encoder.onnx")
        )
        and any(
            os.path.isfile(os.path.join(pf_dir, name))
            for name in ("decoder.int8.onnx", "decoder.onnx")
        )
    )


def _pick_file(directory: str, *candidates: str) -> str:
    """按优先级挑选存在的模型文件，返回绝对路径。"""
    for name in candidates:
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return path
    raise FileNotFoundError(f"模型文件缺失: {directory} 下未找到 {'/'.join(candidates)}")


# ── 模型预下载 ──────────────────────────────────────────────
_RELEASE_BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
# 可下载项: 键为对外模型名；(URL, 就绪标记——下载完成后应存在的相对路径)
SHERPA_MODEL_URLS: dict[str, tuple[str, str]] = {
    "sherpa-sense-voice": (
        f"{_RELEASE_BASE}/{SENSE_VOICE_DIRNAME}.tar.bz2",
        os.path.join(SENSE_VOICE_DIRNAME, "tokens.txt"),
    ),
    "sherpa-streaming-paraformer": (
        f"{_RELEASE_BASE}/{PARAFORMER_DIRNAME}.tar.bz2",
        os.path.join(PARAFORMER_DIRNAME, "tokens.txt"),
    ),
    "sherpa-vad": (
        f"{_RELEASE_BASE}/{SILERO_VAD_FILENAME}",
        SILERO_VAD_FILENAME,
    ),
}


def is_sherpa_model_cached(name: str, cfg: ASRConfig) -> bool:
    """检查指定 sherpa 模型是否已就绪。

    排除残留 ``.part`` 下载文件与 0 字节空文件：下载中断/超时留下的半成品
    不得误判为已缓存，避免运行期加载损坏模型才崩溃。
    """
    entry = SHERPA_MODEL_URLS.get(name)
    if not entry:
        return False
    marker = os.path.join(sherpa_model_root(cfg), entry[1])
    if marker.endswith(".part"):
        return False
    try:
        return os.path.isfile(marker) and os.path.getsize(marker) > 0
    except OSError:
        return False


def _download_with_timeout(url: str, dest: str, timeout: int = 30) -> None:
    """带超时的分块下载（urllib.request.urlopen + 分块写入）。

    urlretrieve 无超时参数，网络挂起时会无限阻塞；改用显式 timeout
    （默认 30 秒），下载过程中不打印进度（与旧行为一致）。

    原子落位：先写 ``dest + ".part"`` 并 fsync，成功后 ``os.replace`` 到最终路径；
    中断/超时残留的 ``.part`` 不会被 ``is_sherpa_model_cached`` 误判为就绪。
    """
    import urllib.request

    part = dest + ".part"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        with open(part, "wb") as fh:
            while True:
                block = resp.read(256 * 1024)
                if not block:
                    break
                fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
    os.replace(part, dest)


def preload_sherpa_model(name: str, cfg: ASRConfig) -> bool:
    """下载并解压指定 sherpa 模型到模型根目录。已就绪则跳过。"""
    entry = SHERPA_MODEL_URLS.get(name)
    if not entry:
        raise ValueError(f"未知的 sherpa 模型: {name}，可选: {', '.join(SHERPA_MODEL_URLS)}")
    if is_sherpa_model_cached(name, cfg):
        logger.info(f"[ASR] sherpa 模型已就绪，跳过下载: {name}")
        return True

    import tarfile

    url, marker = entry
    root = sherpa_model_root(cfg)
    os.makedirs(root, exist_ok=True)
    logger.info(f"[ASR] 开始下载 sherpa 模型: {name} ← {url}")
    try:
        if url.endswith(".tar.bz2"):
            archive = os.path.join(root, os.path.basename(url))
            _download_with_timeout(url, archive)
            with tarfile.open(archive, "r:bz2") as tar:
                tar.extractall(root, filter="data")
            os.remove(archive)
        else:
            _download_with_timeout(url, os.path.join(root, marker))
    except Exception as e:
        logger.warning(f"[ASR] sherpa 模型下载失败 ({name}): {e}")
        return False
    ok = os.path.isfile(os.path.join(root, marker))
    logger.info(f"[ASR] sherpa 模型下载{'完成' if ok else '校验失败'}: {name}")
    return ok


class _VadSegmenter:
    """silero-VAD 切句：输入 16kHz float32 采样，输出 (start, end, samples) 列表。

    sherpa-onnx 1.13 起仅暴露低层 VadModel（逐窗口 is_speech 判定），
    这里自行实现"起止/静音/最长句"状态机。
    """

    # 单句最长时长（秒）：超长强制切句，保证粗转句级时间戳粒度
    MAX_SPEECH_SECONDS = 20.0

    def __init__(self, vad_model_path: str):
        import sherpa_onnx

        vad_config = sherpa_onnx.VadModelConfig()
        vad_config.silero_vad.model = vad_model_path
        vad_config.silero_vad.threshold = 0.5
        vad_config.silero_vad.min_speech_duration = 0.25
        vad_config.silero_vad.min_silence_duration = 0.5
        vad_config.sample_rate = _SAMPLE_RATE
        vad_config.num_threads = 1
        self._vad = sherpa_onnx.VadModel.create(vad_config)
        self._window = self._vad.window_size()
        self._min_speech = self._vad.min_speech_duration_samples()
        self._min_silence = self._vad.min_silence_duration_samples()

    def split(self, samples) -> list[tuple[float, float, object]]:
        import numpy as np

        vad = self._vad
        vad.reset()
        window = self._window
        max_speech = int(self.MAX_SPEECH_SECONDS * _SAMPLE_RATE)

        segments: list[tuple[float, float, object]] = []
        in_speech = False
        speech_start = 0
        silence_run = 0

        n = len(samples)
        for i in range(0, n, window):
            frame = samples[i : i + window]
            if len(frame) < window:  # 末尾不足一窗，补零
                frame = np.pad(frame, (0, window - len(frame)))
            speech = vad.is_speech(frame)
            if speech:
                if not in_speech:
                    in_speech = True
                    speech_start = i
                silence_run = 0
            elif in_speech:
                silence_run += window
                hit_silence = silence_run >= self._min_silence
                hit_max = (i - speech_start) >= max_speech
                if hit_silence or hit_max:
                    seg_samples = samples[speech_start:i]
                    if len(seg_samples) >= self._min_speech:
                        segments.append((
                            speech_start / _SAMPLE_RATE,
                            i / _SAMPLE_RATE,
                            seg_samples,
                        ))
                    in_speech = False
                    silence_run = 0

        if in_speech:  # 收尾未闭合的语音段
            seg_samples = samples[speech_start:]
            if len(seg_samples) >= self._min_speech:
                segments.append((
                    speech_start / _SAMPLE_RATE,
                    n / _SAMPLE_RATE,
                    seg_samples,
                ))
        return segments


class SherpaOnnxEngine:
    """基于 sherpa-onnx 的本地中文 ASR 引擎（SenseVoice + silero-VAD）。"""

    name = "sherpa"

    def __init__(self, cfg: ASRConfig, precision: str = "rough"):
        """
        :param cfg: ASR 配置
        :param precision: rough=实时粗转 / final=下播精转（本引擎两者同模型，
                          参数仅为对齐 LocalWhisperEngine 的构造约定）
        """
        self.cfg = cfg
        self.precision = precision
        # 流式粗转开关：实例级可变，支持监控运行期间热切换
        # （pipeline 线程读、API 线程写，布尔赋值在 CPython 下原子）
        self.streaming_enabled = bool(cfg.sherpa_streaming)
        self._recognizer = None
        self._segmenter: Optional[_VadSegmenter] = None
        # ── 流式粗转状态（streaming_enabled=True 时启用） ──
        self._online = None
        self._online_stream = None
        self._fed_samples = 0        # 当前流已喂入采样数（估算句尾时间）
        self._last_elapsed = -1.0    # 上一分片的 stream_elapsed_start（重连检测）

    # ── 模型加载 ────────────────────────────────────────────

    def _load(self):
        if self._recognizer is not None:
            return
        try:
            import sherpa_onnx
        except ImportError:
            logger.error("[ASR] sherpa-onnx 未安装，请执行 pip install sherpa-onnx")
            raise

        root = sherpa_model_root(self.cfg)
        sv_dir = os.path.join(root, SENSE_VOICE_DIRNAME)
        model_path = _pick_file(sv_dir, "model.int8.onnx", "model.onnx")
        tokens_path = _pick_file(sv_dir, "tokens.txt")
        vad_path = _pick_file(root, SILERO_VAD_FILENAME)

        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=model_path,
            tokens=tokens_path,
            num_threads=self.cfg.sherpa_num_threads,
            use_itn=True,
            debug=False,
        )
        self._segmenter = _VadSegmenter(vad_path)
        logger.info(f"[ASR] sherpa-onnx SenseVoice 加载完成: {model_path}")

    def _recognize(self, samples) -> str:
        """识别一段 16kHz float32 采样，返回去标签后的文本。"""
        stream = self._recognizer.create_stream()
        stream.accept_waveform(_SAMPLE_RATE, samples)
        self._recognizer.decode_stream(stream)
        text = stream.result.text or ""
        return _TAG_RE.sub("", text).strip()

    def _transcribe_samples(self, samples, time_offset: float = 0.0) -> list[TranscriptSegment]:
        """VAD 切句 + 逐句识别，时间戳附加 time_offset。"""
        segments: list[TranscriptSegment] = []
        for start, end, seg_samples in self._segmenter.split(samples):
            text = self._recognize(seg_samples)
            if not text:
                continue
            segments.append(
                TranscriptSegment(
                    start=round(time_offset + start, 2),
                    end=round(time_offset + end, 2),
                    text=text,
                )
            )
        return segments

    @staticmethod
    def _read_wav(path: str):
        """读取 WAV 为 16kHz float32 采样（音频由项目管道产出，格式固定）。"""
        import numpy as np
        import soundfile as sf

        samples, sample_rate = sf.read(path, dtype="float32")
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        if sample_rate != _SAMPLE_RATE:
            raise ValueError(f"采样率不符: {path} 为 {sample_rate}Hz，需 {_SAMPLE_RATE}Hz")
        return np.ascontiguousarray(samples)

    # ── 流式粗转（streaming paraformer，方案阶段 2） ─────────

    def _load_streaming(self):
        """加载 streaming paraformer 在线识别器并初始化流状态。"""
        if self._online is not None:
            return
        try:
            import sherpa_onnx
        except ImportError:
            logger.error("[ASR] sherpa-onnx 未安装，请执行 pip install sherpa-onnx")
            raise

        root = sherpa_model_root(self.cfg)
        pf_dir = os.path.join(root, PARAFORMER_DIRNAME)
        encoder = _pick_file(pf_dir, "encoder.int8.onnx", "encoder.onnx")
        decoder = _pick_file(pf_dir, "decoder.int8.onnx", "decoder.onnx")
        tokens = _pick_file(pf_dir, "tokens.txt")

        self._online = sherpa_onnx.OnlineRecognizer.from_paraformer(
            encoder=encoder,
            decoder=decoder,
            tokens=tokens,
            num_threads=self.cfg.sherpa_num_threads,
            sample_rate=_SAMPLE_RATE,
            feature_dim=80,
            enable_endpoint_detection=True,
            # 直播口语停顿少：rule3 强制 15s 切句，保证粗转展示延迟有上限
            rule1_min_trailing_silence=2.4,
            rule2_min_trailing_silence=1.2,
            rule3_min_utterance_length=15.0,
            debug=False,
        )
        self._reset_stream()
        logger.info(f"[ASR] sherpa-onnx streaming paraformer 加载完成: {pf_dir}")

    def _reset_stream(self):
        """重置在线流状态（初始 / 拉流重连后调用）。"""
        self._online_stream = self._online.create_stream()
        self._fed_samples = 0

    def _transcribe_chunk_streaming(self, chunk: ChunkInfo) -> list[TranscriptSegment]:
        """流式粗转：跨分片连续喂入，按 endpoint 切句做前缀差分返回。

        时间戳为估算值：句尾 ≈ 已喂入采样对应的播放时刻（分片内相对秒），
        粗转仅用于实时展示，下播后由精转覆盖，精度可接受。
        """
        self._load_streaming()

        # 拉流重连检测：有效播放偏移回退说明换了新流，旧上下文作废
        if 0 <= chunk.stream_elapsed_start < self._last_elapsed - 1.0:
            logger.info("[ASR] 检测到拉流重连，重置流式识别状态")
            self._reset_stream()
        self._last_elapsed = chunk.stream_elapsed_start

        samples = self._read_wav(chunk.path)
        chunk_start_fed = self._fed_samples

        stream = self._online_stream
        stream.accept_waveform(_SAMPLE_RATE, samples)
        while self._online.is_ready(stream):
            self._online.decode_stream(stream)
        self._fed_samples += len(samples)

        segments: list[TranscriptSegment] = []
        if self._online.is_endpoint(stream):
            # reset 后 result 只含当前句，无需前缀差分
            text = (self._online.get_result(stream) or "").strip()
            # 句尾时刻 ≈ 本片喂入时长（粗转展示用估算，精转会覆盖）
            end_rel = min(float(chunk.duration), (self._fed_samples - chunk_start_fed) / _SAMPLE_RATE)
            if text:
                segments.append(TranscriptSegment(start=0.0, end=round(end_rel, 2), text=text))
            self._online.reset(stream)
        # 未到句尾：持续累计，本片段不出结果（延迟到句尾为止）
        return segments

    # ── ASREngine 接口 ──────────────────────────────────────

    def transcribe_chunk(self, chunk: ChunkInfo) -> list[TranscriptSegment]:
        """实时粗转：输入分片，输出段内相对时间戳的句子列表。"""
        if self.streaming_enabled:
            try:
                return self._transcribe_chunk_streaming(chunk)
            except Exception as e:
                logger.warning(f"[ASR] sherpa 流式分片 {chunk.index} 转写失败: {e}")
                raise
        self._load()
        try:
            samples = self._read_wav(chunk.path)
            return self._transcribe_samples(samples)
        except Exception as e:
            logger.warning(f"[ASR] sherpa 分片 {chunk.index} 转写失败: {e}")
            raise

    def transcribe_file(
        self,
        wav_path: str,
        high_precision: bool = True,
        *,
        cancel_event=None,
    ) -> Iterator[TranscriptSegment]:
        """整段转写（精转），时间为相对文件起点的全局秒，按窗口流式产出。

        使用 ``soundfile.SoundFile`` 分块读取，内存与总时长解耦（V2 §9.4），
        不调用 ``sf.read`` 读取整份文件；输出语义与旧实现完全一致。
        """
        import numpy as np
        import soundfile as sf

        self._load()
        window = _FINAL_WINDOW_SECONDS * _SAMPLE_RATE
        with sf.SoundFile(wav_path) as sf_file:
            if sf_file.samplerate != _SAMPLE_RATE:
                raise ValueError(
                    f"采样率不符: {wav_path} 为 {sf_file.samplerate}Hz，需 {_SAMPLE_RATE}Hz"
                )
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return
                block = sf_file.read(window, dtype="float32")
                if len(block) == 0:
                    break
                if block.ndim > 1:
                    block = block.mean(axis=1)
                offset = sf_file.tell() - len(block)
                offset_sec = offset / _SAMPLE_RATE
                segments = self._transcribe_samples(
                    np.ascontiguousarray(block), time_offset=offset_sec
                )
                for segment in segments:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    yield segment

    def close(self) -> None:
        self._recognizer = None
        self._segmenter = None
        self._online = None
        self._online_stream = None
        logger.info("[ASR] sherpa-onnx 引擎已关闭")

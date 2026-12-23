# coding: utf-8
"""ASR 公共数据结构与引擎接口定义。"""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Iterator, Protocol, runtime_checkable


@dataclass
class ChunkInfo:
    """一个音频分片的元信息，由 AudioCapturer 产出、转写管线消费。"""

    index: int
    """分片序号，全局递增（重连后不回退，保证文件名唯一）。"""

    path: str
    """chunk_NNNN.wav 的绝对路径（16kHz/16bit/mono，独立可播放）。"""

    wall_clock_start: float
    """分片音频起点的估算墙钟时间；按PCM时间轴推进，独立于落盘时间。"""

    stream_elapsed_start: float
    """相对本次拉流起点的有效播放偏移（秒），已扣除重连空洞。"""

    duration: float
    """分片实际时长（秒）；末尾分片可能不足配置的分片时长。"""


@dataclass
class TranscriptSegment:
    """ASR 引擎产出的一句话。

    - transcribe_chunk 场景：start/end 为分片内相对秒；
    - transcribe_file 场景：start/end 为相对整个文件起点的全局秒。
    """

    start: float
    end: float
    text: str
    confidence: float = 0.0


@runtime_checkable
class ASREngine(Protocol):
    """语音识别引擎统一接口（本地 Whisper 与云端 Provider 共同实现）。"""

    name: str

    def transcribe_chunk(self, chunk: ChunkInfo) -> list[TranscriptSegment]:
        """实时粗转：转写一个分片，返回段内相对时间戳的句子列表。"""
        ...

    def transcribe_file(
        self,
        wav_path: str,
        high_precision: bool = True,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[TranscriptSegment]:
        """整段转写（下播精转）：逐句生成，时间为相对文件起点的全局秒。

        ``cancel_event`` 是协作式取消信号；引擎应在可控边界（窗口或句段）检查，
        模型内部单次调用无法立即中断时由调用方继续显示“正在取消”。
        """
        ...

    def close(self) -> None:
        """释放引擎资源（模型显存、WebSocket 连接等）。"""
        ...

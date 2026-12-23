# coding: utf-8
"""云端 ASR 共享分片工具：WAV PCM 读取、按时长切片、WAV 头重写、重叠去重与时间轴切句。

供"逐片上传"的云端引擎复用（``MimoAsrEngine`` / ``QwenAudioFlashEngine``）：

- 项目 ``extract_audio`` 统一产出 16kHz/16bit/mono WAV，故直接切 PCM 字节；
- 切片不依赖 ffmpeg 子进程：扫描 RIFF 定位 data 块 → 按字节切分 → 重写 WAV 头；
- 时间轴约定：云端同步 ASR 不返回句子时间戳，句级时间在片窗内按字符占比均分，
  仅为导出文稿（SRT/CSV/MD）提供可用刻度，不宣称精确时间。
"""

from __future__ import annotations

import base64
import mmap
import struct
from pathlib import Path
from typing import Iterator

from services.transcribe.models import CloudProviderError, TranscriptRecord

# 项目 extract_audio 固定产出 16kHz/16bit/mono WAV
SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # 16bit 单声道
WAV_HEADER_BYTES = 44

# 重叠去重：匹配长度下限（字符），低于该值视为巧合，不去重
MIN_OVERLAP_CHARS = 2
# 重叠去重：匹配长度上限（字符）——重叠音频通常仅 1~2 秒，重复文本很短
MAX_OVERLAP_CHARS = 60


def read_wav_pcm(path: Path) -> bytes:
    """读取 WAV 的 PCM data 块（容忍非标准头：按 chunk 结构扫描定位 data）。

    使用只读 mmap 扫描头部，避免先把整个文件读成 bytes 再复制一份 PCM
    （长音频时峰值内存约为原来的 2/3）。
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise CloudProviderError(f"无法读取音频文件: {path}") from exc
    if size < 12:
        raise CloudProviderError("音频不是有效的 WAV 文件（仅支持 wav 格式）")
    with path.open("rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as raw:
        if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
            raise CloudProviderError("音频不是有效的 WAV 文件（仅支持 wav 格式）")
        pos = 12
        while pos + 8 <= size:
            chunk_id = raw[pos:pos + 4]
            (chunk_size,) = struct.unpack("<I", raw[pos + 4:pos + 8])
            if chunk_id == b"data":
                return raw[pos + 8:pos + 8 + chunk_size]
            pos += 8 + chunk_size + (chunk_size & 1)  # chunk 按 2 字节对齐
    raise CloudProviderError("WAV 文件中未找到 PCM 数据块")


def split_pcm(
    pcm: bytes,
    chunk_duration_sec: float,
    overlap_sec: float,
) -> list[tuple[float, bytes]]:
    """把整段 PCM 切成 ``(起始秒, 片PCM)`` 列表。

    Args:
        pcm: 16kHz/16bit/mono 原始 PCM 字节。
        chunk_duration_sec: 每片时长（秒，含重叠部分）。
        overlap_sec: 相邻片重叠（秒），避免句子被拦腰切断丢字，
            重叠文本由 :func:`strip_overlap` 去重。
    """
    chunk_bytes = int(chunk_duration_sec * BYTES_PER_SECOND)
    overlap_bytes = int(overlap_sec * BYTES_PER_SECOND)
    if chunk_bytes <= 0:
        raise ValueError("chunk_duration_sec 必须大于 0")
    if overlap_bytes < 0:
        raise ValueError("overlap_sec 不能为负数")
    step = chunk_bytes - overlap_bytes
    if step <= 0:
        raise ValueError("chunk_duration_sec 必须大于 overlap_sec")

    chunks: list[tuple[float, bytes]] = []
    pos = 0
    total = len(pcm)
    while pos < total:
        end = min(pos + chunk_bytes, total)
        chunks.append((pos / BYTES_PER_SECOND, pcm[pos:end]))
        if end >= total:
            break
        pos += step
    return chunks


def build_wav(pcm: bytes) -> bytes:
    """为标准 16kHz/16bit/mono PCM 数据生成完整 WAV 字节。"""
    data_size = len(pcm)
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + data_size)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16)
        + b"data"
        + struct.pack("<I", data_size)
    )
    return header + pcm


def pcm_data_uri(pcm: bytes) -> str:
    """PCM → 完整 WAV → ``data:audio/wav;base64,...`` URI（云端 Base64 直传）。"""
    encoded = base64.b64encode(build_wav(pcm)).decode("ascii")
    return "data:audio/wav;base64," + encoded


def strip_overlap(prev_text: str, text: str) -> str:
    """裁掉本片开头与上一片结尾重复的重叠文本（最长公共前后缀匹配）。

    重叠音频只有 1~2 秒，重复文本通常很短；匹配长度上限取
    ``MAX_OVERLAP_CHARS`` 字符，低于 ``MIN_OVERLAP_CHARS`` 的匹配视为巧合，不去重。
    """
    if not prev_text or not text:
        return text
    tail = prev_text[-MAX_OVERLAP_CHARS:]
    for length in range(min(len(tail), len(text)), MIN_OVERLAP_CHARS - 1, -1):
        if tail.endswith(text[:length]):
            return text[length:].lstrip()
    return text


def sentence_windows(text: str, window_start: float, window_end: float):
    """按句末标点切句，在时间窗内按字符占比均分，yield ``(start, end, 句)``。

    离线转写记录与直播分片段共用该切分逻辑。
    """
    import re

    text = (text or "").strip()
    if not text:
        return
    parts = [p for p in re.split(r"(?<=[。！？!?；;\n])", text) if p and p.strip()]
    if not parts:
        return
    total_len = sum(len(p) for p in parts) or 1
    span = max(0.001, float(window_end) - float(window_start))
    cursor = float(window_start)
    for part in parts:
        ratio = len(part) / total_len
        start = cursor
        cursor = min(float(window_end), cursor + span * ratio)
        yield start, cursor, part.strip()


def split_sentences_to_records(
    text: str,
    window_start: float,
    window_end: float,
    engine_name: str,
    *,
    start_index: int = 0,
) -> Iterator[TranscriptRecord]:
    """把整片文本按标点切句，时间在 ``[window_start, window_end]`` 内按字符占比均分。

    云端同步 ASR 模型不返回句子时间戳，该时间轴仅为导出文稿提供可用刻度，
    不宣称精确时间。``index`` 片内序号仅作调试参考，runner 会重新编号。
    """
    index = start_index * 1000
    for start, end, part in sentence_windows(text, window_start, window_end):
        index += 1
        yield TranscriptRecord(
            index=index,
            start_sec=round(start, 3),
            end_sec=round(end, 3),
            text=part,
            engine=engine_name,
            confidence_raw=None,
            confidence_type="unknown",
            segment_index=start_index,
        )

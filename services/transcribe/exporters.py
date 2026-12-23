# coding: utf-8
"""音频转写 —— 离线文稿渲染与原子落盘（MD/CSV/SRT/TXT）。


- 时间统一支持超过 24 小时（小时不取模）；
- CSV 使用 ``csv.writer`` 处理转义，并对 ``= + - @`` 开头文本做公式注入防护；
- CSV 以 ``utf-8-sig`` 编码（由写盘方负责），其余格式 UTF-8；
- 四种文件先写临时文件再 ``Path.replace`` 原子替换。
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Optional

from .models import safe_task_dir, task_dir

# Markdown 需转义的特殊字符（V2 §11.2）；`.` 不转义（文件扩展名常见，且非结构性风险）
_MD_ESCAPE_CHARS = set("\\`*_{}[]()#+-!>|")
# CSV 公式注入危险首字符（V2 §11.3）
_CSV_DANGEROUS_PREFIXES = ("=", "+", "-", "@")


def format_clock(seconds: float, with_ms: bool = False) -> str:
    """将秒数转为 ``HH:MM:SS``（或 ``HH:MM:SS.mmm``），小时不取模（支持超 24h）。"""
    seconds = max(0.0, float(seconds))
    total_ms = int(round(seconds * 1000))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    if with_ms:
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    return f"{h:02d}:{m:02d}:{s:02d}"


def _format_srt_clock(seconds: float) -> str:
    """SRT 时间码 ``HH:MM:SS,mmm``（逗号分隔毫秒）。"""
    return format_clock(seconds, with_ms=True).replace(".", ",", 1)


def _escape_md(text: str) -> str:
    """转义 Markdown 特殊字符，防止元信息/文件名/文本破坏版式。"""
    return "".join("\\" + c if c in _MD_ESCAPE_CHARS else c for c in text)


def _csv_guard(text: str) -> str:
    """CSV 公式注入防护：去除前导空白后首字符为 ``= + - @`` 则前置单引号（V2 §11.3）。"""
    stripped = text.lstrip(" \t\r\n")
    if stripped and stripped[0] in _CSV_DANGEROUS_PREFIXES:
        return "'" + text
    return text


def _record_value(rec: dict, key: str, default=None):
    return rec.get(key, default)


def _merge_paragraphs(records: list[dict]) -> list[list[dict]]:
    """将间隔小于 2 秒的短句合并为段落（仅 Markdown 展示层，V2 §11.2）。"""
    if not records:
        return []
    groups: list[list[dict]] = []
    current = [records[0]]
    for rec in records[1:]:
        gap = float(rec.get("start_sec", 0) or 0) - float(current[-1].get("end_sec", 0) or 0)
        if gap < 2.0:
            current.append(rec)
        else:
            groups.append(current)
            current = [rec]
    groups.append(current)
    return groups


def render_md_offline(records: list[dict], meta: dict) -> str:
    """渲染 Markdown 文稿（V2 §11.2）。"""
    title = _escape_md(str(meta.get("display_name") or "未知"))
    duration_sec = meta.get("duration_sec")
    duration_text = format_clock(duration_sec) if duration_sec else "未知"
    # 用户可控元信息进 Markdown 表格前统一转义（与 display_name 处理一致，V2 §11.2）
    extractor = _escape_md(str(meta.get("extractor", "本地 ffmpeg（16kHz/16bit/mono）")))
    engine = _escape_md(str(meta.get("engine", "未知")))
    transcribed_at = _escape_md(str(meta.get("transcribed_at", "")))
    records_count = _escape_md(str(meta.get("records_count", len(records))))
    parts = [
        f"# 视频语音转写文稿：{title}\n",
        "| 元信息 | 值 |",
        "|---|---|",
        f"| 视频 | {title} |",
        f"| 时长 | {duration_text} |",
        f"| 音频提取 | {extractor} |",
        f"| 识别引擎 | {engine} |",
        f"| 转写时间 | {transcribed_at} |",
        f"| 语句数 | {records_count} |",
        "",
        "> 免责声明：本文稿由机器自动转写生成，可能存在错误，仅供参考。",
        "",
    ]

    groups = _merge_paragraphs(records)
    # 超过 200 句时按时间均匀选取最多 20 个目录锚点（V2 §11.2）
    if len(records) > 200:
        parts.append("## 目录\n")
        step = max(1, len(records) // 20)
        for rec in records[::step][:20]:
            parts.append(f"- {format_clock(float(rec.get('start_sec', 0) or 0))}")
        parts.append("")

    for group in groups:
        start = float(group[0].get("start_sec", 0) or 0)
        text = " ".join(_escape_md(str(r.get("text", ""))) for r in group)
        parts.append(f"## {format_clock(start)}\n\n{text}\n")
    return "\n".join(parts)


def render_csv_offline(records: list[dict], meta: dict) -> str:
    """渲染 CSV 文稿（不含 BOM，编码由调用方处理；V2 §11.3）。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "序号", "开始时间", "结束时间", "开始偏移(秒)", "结束偏移(秒)",
        "时长(秒)", "文本", "置信度原始值", "置信度类型", "引擎",
    ])
    for rec in records:
        start = float(rec.get("start_sec", 0) or 0)
        end = float(rec.get("end_sec", 0) or 0)
        confidence = rec.get("confidence_raw")
        writer.writerow([
            rec.get("index", ""),
            format_clock(start),
            format_clock(end),
            round(start, 2),
            round(end, 2),
            round(max(0.0, end - start), 2),
            _csv_guard(str(rec.get("text", ""))),
            "" if confidence is None else confidence,
            rec.get("confidence_type", ""),
            rec.get("engine", ""),
        ])
    return buf.getvalue()


def render_srt_offline(records: list[dict]) -> str:
    """渲染 SRT 字幕（V2 §11.4）。"""
    blocks = []
    for i, rec in enumerate(records, 1):
        start = float(rec.get("start_sec", 0) or 0)
        end = float(rec.get("end_sec", start) or start)
        if end <= start:
            end = start + 0.001
        blocks.append(
            f"{i}\n{_format_srt_clock(start)} --> {_format_srt_clock(end)}\n{rec.get('text', '')}\n"
        )
    return "\n".join(blocks) + ("\n" if blocks else "")


def render_txt_offline(records: list[dict]) -> str:
    """渲染 TXT 文稿：``[HH:MM:SS] 文本`` 逐行（V2 §11.4）。"""
    lines = []
    for rec in records:
        start = float(rec.get("start_sec", 0) or 0)
        lines.append(f"[{format_clock(start)}] {rec.get('text', '')}")
    return "\n".join(lines) + ("\n" if lines else "")


def _atomic_write(path: Path, data: bytes) -> None:
    """先写唯一后缀临时文件、fsync 后再原子替换，避免暴露半写入文稿（V2 §11.1）。"""
    import os
    import uuid

    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def write_all_exports(task_id: str, records: list[dict], meta: dict, root: Optional[Path] = None) -> list[str]:
    """生成四种文稿并原子落盘，返回文件名列表（V2 §11.1）。

    ``root`` 为 None 时沿用全局 ``models.task_dir``，否则用 ``root / task_id``；
    均经 ``safe_task_dir`` 校验 task_id（防目录穿越），非法 ID 抛 ``TranscribeError``。
    """
    d = task_dir(task_id) if root is None else safe_task_dir(root, task_id)
    d.mkdir(parents=True, exist_ok=True)

    _atomic_write(d / "transcript.md", render_md_offline(records, meta).encode("utf-8"))
    _atomic_write(d / "transcript.csv", render_csv_offline(records, meta).encode("utf-8-sig"))
    _atomic_write(d / "transcript.srt", render_srt_offline(records).encode("utf-8"))
    _atomic_write(d / "transcript.txt", render_txt_offline(records).encode("utf-8"))

    return ["transcript.md", "transcript.csv", "transcript.srt", "transcript.txt"]

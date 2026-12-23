"""文稿生成器：TXT / MD / SRT / CSV 格式

渲染函数（render_*）返回字符串，供实时导出接口直接使用；
write_transcripts 落盘版本复用同一套渲染逻辑，保证格式一致。
"""

import csv
import io
import math
import os
import tempfile
import time
from datetime import timedelta


def is_transcript_record(record: dict) -> bool:
    """Recognized speech has a valid offset; system messages never do."""
    if not isinstance(record, dict) or record.get("message_action") != "语音":
        return False
    if not str(record.get("message_content") or "").strip() or record.get("message_content") == "[噪音/静音已过滤]":
        return False
    try:
        offset = float(record["start_offset"])
        return math.isfinite(offset) and offset >= 0 and not isinstance(record["start_offset"], bool)
    except (KeyError, TypeError, ValueError):
        return False


def _valid_records(records: list[dict]) -> list[dict]:
    """过滤空文本与噪音标记记录。"""
    return [r for r in records if r.get("message_content") and r.get("message_content") != "[噪音/静音已过滤]"]


def _format_srt_time(seconds: float) -> str:
    """将秒数转为 SRT 时间码 HH:MM:SS,mmm"""
    td = timedelta(seconds=seconds)
    total_seconds = int(td.total_seconds())
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    ms = int((seconds - int(seconds)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _format_md_time(seconds: float) -> str:
    """将秒数转为 [MM:SS]"""
    td = timedelta(seconds=seconds)
    total_seconds = int(td.total_seconds())
    m = total_seconds // 60
    s = total_seconds % 60
    return f"[{m:02d}:{s:02d}]"


def render_txt(records: list[dict]) -> str:
    """TXT 文稿：[MM:SS] 文本 逐行。"""
    lines = []
    for rec in _valid_records(records):
        start = rec.get("start_offset", 0)
        # _format_md_time 已带方括号，无需再包一层
        lines.append(f"{_format_md_time(start)} {rec.get('message_content', '')}")
    return "\n".join(lines) + "\n"


def render_md(records: list[dict], meta: dict) -> str:
    """Markdown 文稿：带头信息 + 免责声明 + 逐句小节。"""
    valid = _valid_records(records)
    parts = [
        "# 直播语音转写文稿\n",
        f"- **直播间:** {meta.get('room_name', '未知')}",
        f"- **日期:** {meta.get('date', '未知')}",
        f"- **引擎:** {meta.get('engine', '未知')}",
        f"- **模式:** {meta.get('mode', '未知')}",
        f"- **语句数:** {len(valid)}",
        "\n---\n",
        "> **免责声明**: 此文稿由机器自动转写生成，可能存在错误，仅供参考。\n",
    ]
    if meta.get("incomplete"):
        parts.append("> 本场转写不完整，存在识别失败、丢弃或尚未处理的分片。\n")
    for rec in valid:
        start = rec.get("start_offset", 0)
        parts.append(f"### {_format_md_time(start)}\n\n{rec.get('message_content', '')}\n")
    return "\n".join(parts)


def render_csv(records: list[dict]) -> str:
    """CSV 文稿：带表头，utf-8-sig（Excel 兼容）由调用方保证。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间", "流内偏移(秒)", "时长(秒)", "文本", "置信度", "草稿", "引擎"])
    for rec in _valid_records(records):
        writer.writerow([
            rec.get("timestamp", ""),
            rec.get("start_offset", 0),
            round(rec.get("duration", 0), 2),
            rec.get("message_content", ""),
            rec.get("confidence", 0),
            "是" if rec.get("draft_flag", True) else "否",
            rec.get("engine", ""),
        ])
    return buf.getvalue()


def render_srt(records: list[dict]) -> str:
    """SRT 字幕：按有效语音记录生成序号与时间码。"""
    buf = io.StringIO()
    for idx, rec in enumerate(_valid_records(records), 1):
        start = rec.get("start_offset", 0)
        end = start + rec.get("duration", 2)
        buf.write(f"{idx}\n")
        buf.write(f"{_format_srt_time(start)} --> {_format_srt_time(end)}\n")
        buf.write(f"{rec.get('message_content', '')}\n\n")
    return buf.getvalue()


def _write_atomic(path: str, content: str) -> None:
    """Write via a unique temp file so readers never see a truncated transcript."""
    directory = os.path.dirname(path) or "."
    fd, tmp_name = tempfile.mkstemp(
        dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        try:
            os.replace(tmp_name, path)
        except PermissionError:
            # Windows 上目标文件可能正被下载读取，稍后重试一次。
            time.sleep(0.2)
            os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def write_transcripts(audio_dir_parent: str, records: list[dict], meta: dict) -> list[str]:
    """生成三份文稿文件
    
    :param audio_dir_parent: audio 目录的父目录（文稿放与此同级或内部）
    :param records: 语音记录列表（按 start_offset 排序）
    :param meta: 元信息 dict，应有 room_name, date, engine, mode 等
    :return: 生成的文件路径列表
    """
    os.makedirs(audio_dir_parent, exist_ok=True)

    file_paths = []

    # ——— TXT ———
    txt_path = os.path.join(audio_dir_parent, "transcript.txt")
    _write_atomic(txt_path, render_txt(records))
    file_paths.append(txt_path)

    # ——— MD ———
    md_path = os.path.join(audio_dir_parent, "transcript.md")
    _write_atomic(md_path, render_md(records, meta))
    file_paths.append(md_path)

    # ——— SRT ———
    srt_path = os.path.join(audio_dir_parent, "transcript.srt")
    _write_atomic(srt_path, render_srt(records))
    file_paths.append(srt_path)

    return file_paths

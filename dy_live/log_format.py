# coding=utf-8
"""直播日志的格式归一与游标工具。

这里只放**无状态**的纯函数：给定输入即得输出，不读写 ``_monitors``、
不缓存文件句柄。带状态的读写与导出留在 ``dy_live.server``，因为它们需要
monitor 注册表与日志目录配置。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from pathlib import Path

# 商品事件字段在归一化后保留，顺序即 CSV 列顺序的一部分。
PRODUCT_EVENT_FIELDS = (
    "event_type",
    "message_id",
    "product_title",
    "product_price_string",
    "product_shop_name",
    "product_shop_url",
    "product_image_url",
    "schema_version",
)

LIVE_LOG_CSV_HEADERS = [
    "时间", "监控ID", "直播间", "主播昵称", "主播数值ID", "主播抖音号", "主播sec_uid", "直播间标题",
    "观众昵称", "观众数值ID", "观众抖音号", "观众sec_uid", "消息时间", "消息动作", "消息内容",
    "商品事件", "商品消息ID", "商品标题", "商品价格", "店铺名称", "店铺链接", "商品图片", "商品Schema版本",
]

_ACTION_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$", flags=re.DOTALL)
_LINE_TIME_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$", flags=re.DOTALL)
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


def log_segments(log_path: Path) -> list[Path]:
    """返回主文件 + 轮转归档段，按时间顺序（旧→新）。

    归档段命名：``live_{id}_{mid}.jsonl.<YYYYmmdd_HHMMSS>``；
    glob ``{name}.*`` 匹配全部归档段（不匹配 exports 子目录）。
    ASR 合并残留的 ``.jsonl.tmp`` 临时文件不是日志段，一律排除。
    """
    segments = sorted(
        p for p in log_path.parent.glob(f"{log_path.name}.*")
        if not p.name.endswith((".tmp", ".merge-input"))
    )
    if log_path.exists():
        segments.append(log_path)
    consumed = set()
    for segment in segments:
        try:
            with segment.open("r", encoding="utf-8") as handle:
                first = next((line for line in handle if line.strip()), "")
                # 仅首行带合并清单标记才解析 JSON，保持列表页「只读首条记录」的开销基线
                if "_compacted_segments" not in first:
                    continue
                consumed.update(json.loads(first).get("_compacted_segments", []))
        except (OSError, ValueError, AttributeError):
            continue
    return [segment for segment in segments if segment == log_path or segment.name not in consumed]


def log_cursor(record: dict) -> str:
    return f"{record.get('timestamp', '')}|{record.get('entry_id', '')}"


def cursor_key(cursor: str | None) -> tuple[str, str] | None:
    if not cursor:
        return None
    timestamp, separator, entry_id = cursor.partition("|")
    if not separator or not timestamp or not entry_id:
        return None
    return timestamp, entry_id


def record_key(record: dict) -> tuple[str, str]:
    return str(record.get("timestamp", "")), str(record.get("entry_id", ""))


def ensure_record_identity(record: dict) -> dict:
    """给缺失 entry_id 的旧记录补一个确定性 ID，保证游标可往返、分页不截断。"""
    if str(record.get("entry_id") or "").strip():
        return record
    raw = "|".join(str(record.get(key) or "") for key in ("timestamp", "line", "message_content", "viewer_nickname"))
    record["entry_id"] = "h:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return record


def parse_live_start(value: object) -> datetime.datetime | None:
    """Interpret legacy local timestamps and normalize aware ones to China time."""
    china = datetime.timezone(datetime.timedelta(hours=8))
    try:
        if isinstance(value, (int, float)):
            return datetime.datetime.fromtimestamp(value, tz=china)
        started = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (started if started.tzinfo else started.replace(tzinfo=china)).astimezone(china)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def split_log_message(message: object) -> tuple[str, str]:
    text = str(message or "").strip()
    action_match = _ACTION_RE.match(text)
    if action_match:
        return action_match.group(1).strip() or "系统", action_match.group(2).strip()
    return "系统", text


def normalize_log_record(record: dict) -> dict[str, str]:
    """Expose legacy and new log records in one structured shape."""
    timestamp = str(record.get("timestamp") or "")
    line = str(record.get("line") or "")
    message_time = str(record.get("message_time") or "")
    raw_message = line
    line_time_match = _LINE_TIME_RE.match(line)
    if line_time_match:
        message_time = message_time or line_time_match.group(1)
        raw_message = line_time_match.group(2)
    if not message_time and len(timestamp) >= 19:
        message_time = timestamp[11:19]
    action = str(record.get("message_action") or "")
    content = str(record.get("message_content") or "")
    if not action:
        action, parsed_content = split_log_message(raw_message)
        content = content or parsed_content
    normalized = {
        "timestamp": timestamp,
        "monitor_id": str(record.get("monitor_id") or ""),
        "room_name": str(record.get("room_name") or ""),
        "message_time": message_time,
        "message_action": action,
        "message_content": content,
    }
    for key in ("viewer_nickname", "viewer_user_id", "viewer_display_id", "viewer_sec_uid"):
        if key in record:
            normalized[key] = str(record.get(key) or "")
    for key in PRODUCT_EVENT_FIELDS:
        if key in record:
            normalized[key] = str(record.get(key) or "")
    return normalized


def safe_csv_cell(value: object) -> str:
    text = str(value or "")
    return f"'{text}" if text.lstrip().startswith(_CSV_FORMULA_PREFIXES) else text

# coding: utf-8
"""音频转写 —— 转写记录 JSONL 持久化（追加、分页读取、计数）。


记录目录使用 ``models.task_dir(task_id)``；每条记录完整序列化后单行写入并 flush。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator, Optional

from .models import TranscriptRecord, safe_task_dir, task_dir


def _task_dir(task_id: str, root: Optional[Path] = None):
    """任务工作目录：``root`` 为 None 时沿用全局 ``models.task_dir``，否则用 ``root / task_id``。

    均经 ``safe_task_dir`` 校验 task_id（防目录穿越），非法 ID 抛 ``TranscribeError``。
    """
    if root is None:
        return task_dir(task_id)
    return safe_task_dir(root, task_id)


def _records_path(task_id: str, root: Optional[Path] = None):
    d = _task_dir(task_id, root)
    d.mkdir(parents=True, exist_ok=True)
    return d / "records.jsonl"


def append_record(task_id: str, record: TranscriptRecord, root: Optional[Path] = None) -> None:
    """追加一条转写记录到 ``records.jsonl`` 并 flush。"""
    line = json.dumps(record.to_dict(), ensure_ascii=False)
    with open(_records_path(task_id, root), "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()


def read_records(task_id: str, offset: int = 0, limit: int = 200, root: Optional[Path] = None) -> dict:
    """分页读取记录，返回 ``{"items": [dict,...], "total": int}``。

    ``offset``/``total`` 均基于有效记录行计数：空行与坏行（JSON 解析失败）统一跳过，
    不参与分页偏移，保证分页不错位（V2 §6.3）。
    """
    path = _task_dir(task_id, root) / "records.jsonl"
    items: list[dict] = []
    total = 0
    if not path.exists():
        return {"items": items, "total": 0}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            if total - 1 < offset or len(items) >= limit:
                continue
            items.append(rec)
    return {"items": items, "total": total}


def iter_records(task_id: str, root: Optional[Path] = None) -> Iterator[dict]:
    """逐行读取全部记录（导出用）。"""
    path = _task_dir(task_id, root) / "records.jsonl"
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue

# coding=utf-8
"""T1:历史场次列表只读 meta 的 captured_at / 首条记录,不再全量解析 JSONL。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from dy_live import server as live_server
from dy_live import monitor_registry


def _record(index: int, ts: str) -> dict:
    return {
        "timestamp": ts,
        "entry_id": f"entry-{index}",
        "monitor_id": "alpha",
        "room_name": "123",
        "message_action": "消息",
        "message_content": f"第 {index} 条",
        "line": f"[{ts[11:19]}] [消息] 第 {index} 条",
    }


def _write_jsonl(path: Path, records: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _thousand_records() -> list[dict]:
    return [_record(i, f"2026-09-11T10:{i // 60:02d}:{i % 60:02d}.000000+08:00") for i in range(1000)]


@pytest.fixture
def logs_dir(tmp_path, monkeypatch):
    """把 live_logs 目录与监控注册表全部隔离到临时目录/空字典。"""
    monkeypatch.setattr(monitor_registry, "logs_dir", tmp_path)
    with mock.patch.dict(monitor_registry.monitors, {}, clear=True), \
         mock.patch.dict(monitor_registry.finalized_states, {}, clear=True), \
         mock.patch.dict(monitor_registry.completed_transcript_files, {}, clear=True):
        yield tmp_path


@pytest.fixture
def count_json_loads(monkeypatch):
    """统计 list_history_sessions 期间 json.loads 的调用次数(含 meta 文件那一次)。"""
    calls = {"n": 0}
    real_loads = json.loads

    def _counting(*args, **kwargs):
        calls["n"] += 1
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(live_server.json, "loads", _counting)
    return calls


def test_first_ts_uses_meta_captured_at_without_parsing_records(logs_dir, count_json_loads):
    _write_jsonl(logs_dir / "live_123_alpha.jsonl", _thousand_records())
    (logs_dir / "live_123_alpha.meta.json").write_text(json.dumps({
        "schema_version": 1,
        "monitor_id": "alpha",
        "captured_at": "2026-09-11T09:59:58+08:00",
        "last_seen_at": "2026-09-11T10:30:00+08:00",
    }), encoding="utf-8")
    count_json_loads["n"] = 0

    sessions = live_server.list_history_sessions()

    assert [s["monitor_id"] for s in sessions] == ["alpha"]
    assert sessions[0]["first_ts"] == "2026-09-11T09:59:58+08:00"
    assert count_json_loads["n"] <= 2, f"json.loads 被调用 {count_json_loads['n']} 次,说明仍在全量解析 JSONL"


def test_first_ts_keeps_legacy_started_at(logs_dir, count_json_loads):
    _write_jsonl(logs_dir / "live_123_alpha.jsonl", [_record(0, "2026-09-11T10:00:00.000000+08:00")])
    (logs_dir / "live_123_alpha.meta.json").write_text(json.dumps({
        "monitor_id": "alpha",
        "started_at": "2026-09-11T09:00:00+08:00",
    }), encoding="utf-8")

    sessions = live_server.list_history_sessions()

    assert sessions[0]["first_ts"] == "2026-09-11T09:00:00+08:00"


def test_first_ts_without_meta_reads_only_first_record_of_oldest_segment(logs_dir, count_json_loads):
    _write_jsonl(logs_dir / "live_123_alpha.jsonl", _thousand_records())
    # 轮转归档段更早,开始时间应取它的首条有效记录;无 timestamp 的记录要跳过
    _write_jsonl(logs_dir / "live_123_alpha.jsonl.20260911_095959", [
        {"broken": True},
        _record(0, "2026-09-11T09:00:01.000000+08:00"),
    ])
    count_json_loads["n"] = 0

    sessions = live_server.list_history_sessions()

    assert sessions[0]["first_ts"] == "2026-09-11T09:00:01.000000+08:00"
    assert sessions[0]["file_count"] == 2
    assert count_json_loads["n"] <= 2


def test_sessions_sort_by_actual_start_not_file_activity(logs_dir):
    starts = {
        "old": "2025-12-31T23:59:59+08:00",
        "new": "2026-01-01T00:00:00+08:00",
        "same-a": "2025-12-31T16:00:01Z",
        "same-b": "2026-01-01T00:00:01+08:00",
        "unknown": "", "invalid": "invalid-time",
    }
    for index, (mid, started) in enumerate(starts.items()):
        path = logs_dir / f"live_123_{mid}.jsonl"
        _write_jsonl(path, [_record(0, started)])
        # Oldest session gets the newest mtime, deliberately opposing start order.
        os.utime(path, (2000 - index, 2000 - index))
    assert [item["monitor_id"] for item in live_server.list_history_sessions()] == [
        "same-a", "same-b", "new", "old", "invalid", "unknown",
    ]

# coding=utf-8
"""直播导出按开始时间及主播名称管理，同日多场仍保持隔离。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from unittest import mock

import pytest

from dy_live import server as live_server
from dy_live import monitor_registry


def _monitor(monitor_id: str, log_path: Path) -> dict:
    return {
        "id": monitor_id,
        "live_id": "962587880961",
        "anchor_id": "anchor-42",
        "log_path": log_path,
        "session_meta": {
            "captured_at": "2026-09-11T10:00:00+08:00" if monitor_id == "alpha001" else "2026-09-11T10:30:00+08:00",
            "anchor_nickname": "主播中文",
        },
    }


def _write_record(log_path: Path, monitor_id: str, text: str) -> None:
    record = {
        "timestamp": "2026-09-11T10:00:00.000000+08:00",
        "entry_id": f"{monitor_id}-1",
        "monitor_id": monitor_id,
        "room_name": "962587880961",
        "message_action": "消息",
        "message_content": text,
        "line": f"[10:00:00] [消息] {text}",
    }
    log_path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.fixture
def two_sessions(tmp_path, monkeypatch):
    """同一主播(anchor-42)同一天的两场:alpha001 与 beta0002。"""
    monkeypatch.setattr(monitor_registry, "logs_dir", tmp_path)
    alpha_log = tmp_path / "live_962587880961_alpha001.jsonl"
    beta_log = tmp_path / "live_962587880961_beta0002.jsonl"
    _write_record(alpha_log, "alpha001", "第一场")
    _write_record(beta_log, "beta0002", "第二场")
    monitors = {
        "alpha001": _monitor("alpha001", alpha_log),
        "beta0002": _monitor("beta0002", beta_log),
    }
    with mock.patch.dict(monitor_registry.monitors, monitors, clear=True), \
         mock.patch.dict(monitor_registry.finalized_states, {}, clear=True):
        yield tmp_path


def test_filename_differs_per_monitor_on_same_day(two_sessions):
    alpha = live_server.get_log_export_filename("alpha001", export_date="20260911")
    beta = live_server.get_log_export_filename("beta0002", export_date="20260911")

    assert alpha == "2026-09-11_10-00-00_主播中文_直播日志_alpha001.csv"
    assert beta == "2026-09-11_10-30-00_主播中文_直播日志_beta0002.csv"
    assert alpha != beta


def test_aggregate_filename_accepts_legacy_export_date(two_sessions):
    assert live_server.get_log_export_filename(None, export_date="20260911") == "2026-09-11_00-00-00_全部直播_直播日志.csv"


def test_monitor_id_suffix_keeps_full_valid_id():
    with mock.patch.dict(monitor_registry.monitors, {}, clear=True), \
         mock.patch.dict(monitor_registry.finalized_states, {}, clear=True):
        name = live_server.get_log_export_filename("abcdefghij", export_date="20260911")

    assert name == "未知时间_abcdefghij_直播日志_abcdefghij.csv"


def test_two_sessions_export_to_distinct_files(two_sessions):
    first = live_server.export_monitor_logs("alpha001", export_date="20260911")
    second = live_server.export_monitor_logs("beta0002", export_date="20260911")

    assert first is not None and second is not None
    assert first != second
    assert first.is_file() and second.is_file()
    assert "第一场" in first.read_text(encoding="utf-8-sig")
    assert "第二场" in second.read_text(encoding="utf-8-sig")
    assert sorted(p.name for p in (two_sessions / "exports").glob("*.csv")) == [
        "2026-09-11_10-00-00_主播中文_直播日志_alpha001.csv",
        "2026-09-11_10-30-00_主播中文_直播日志_beta0002.csv",
    ]


@pytest.mark.parametrize("meta,expected", [
    ({"anchor_nickname": "  中:文/昵称\\测试?*<>|\"\n尾巴. "}, "中_文_昵称_测试_尾巴"),
    ({"anchor_nickname": "中" * 80}, "中" * 60),
    ({"anchor_display_id": "display-42"}, "display-42"),
    ({}, "962587880961"),
])
def test_nickname_is_windows_safe_and_falls_back(two_sessions, meta, expected):
    monitor_registry.monitors["alpha001"]["session_meta"] = {
        "captured_at": "2026-09-11T02:00:00Z", **meta,
    }
    name = live_server.get_live_export_filename("alpha001", "最终文稿", "txt")
    assert name == f"2026-09-11_10-00-00_{expected}_最终文稿_alpha001.txt"
    assert not re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', name)


def test_archived_session_name_uses_meta_without_active_registry(two_sessions):
    monitor_registry.monitors.clear()
    (two_sessions / "live_962587880961_alpha001.meta.json").write_text(json.dumps({
        "captured_at": "2026-09-11T09:00:00+08:00", "anchor_nickname": "历史主播",
    }), encoding="utf-8")
    assert live_server.get_live_export_filename("alpha001", "实时文稿", "md") == (
        "2026-09-11_09-00-00_历史主播_实时文稿_alpha001.md"
    )


def test_legacy_rotation_start_is_used_without_metadata(two_sessions):
    monitor_registry.monitors.clear()
    archive = two_sessions / "live_962587880961_alpha001.jsonl.20260911_095959"
    archive.write_text(json.dumps({"timestamp": "2026-09-11T09:00:00+08:00"}) + "\n", encoding="utf-8")
    assert live_server.get_log_export_filename("alpha001").startswith("2026-09-11_09-00-00_962587880961_")

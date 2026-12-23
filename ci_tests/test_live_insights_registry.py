# coding=utf-8
"""直播洞察的路径发现与日志窗口。

职责边界：
- `api.live` 负责「哪些日志属于本场」（活跃注册表 + 磁盘兜底）；
- `utils.live_insights` 只负责读取给定路径并计算窗口，不依赖直播运行时。

历史回归：洞察模块曾直接导入 `dy_live.server._monitors`，状态迁出后导入失效
且无测试覆盖；本文件锁定当前职责划分。
"""

from __future__ import annotations

import json

import pytest

from api import live as live_api
from dy_live import monitor_registry
from utils import live_insights


@pytest.fixture(autouse=True)
def _isolated_registry(monkeypatch):
    monkeypatch.setattr(monitor_registry, "monitors", {})
    monkeypatch.setattr(monitor_registry, "finalized_states", {})
    yield


def test_active_monitor_ids_reads_registry():
    assert live_api._active_monitor_ids() == []

    with monitor_registry.lock:
        monitor_registry.monitors["a"] = {"live_id": "1"}
        monitor_registry.monitors["b"] = {"live_id": "2"}

    assert live_api._active_monitor_ids() == ["a", "b"]


def test_active_monitor_ids_ignores_empty_keys():
    with monitor_registry.lock:
        monitor_registry.monitors[""] = {"live_id": "0"}
        monitor_registry.monitors["real"] = {"live_id": "1"}

    assert live_api._active_monitor_ids() == ["real"]


def test_insight_paths_use_registered_log_path(tmp_path):
    log = tmp_path / "live_1_a.jsonl"
    log.write_text("", encoding="utf-8")

    with monitor_registry.lock:
        monitor_registry.monitors["a"] = {"live_id": "1", "log_path": log}

    assert live_api._insight_log_paths("a") == [log]


def test_insight_paths_fall_back_to_disk_for_stopped_session(tmp_path, monkeypatch):
    stopped = tmp_path / "live_1_stopped.jsonl"
    stopped.write_text("", encoding="utf-8")
    monkeypatch.setattr("dy_live.monitor_registry.logs_dir", tmp_path, raising=False)

    paths = live_api._insight_log_paths("stopped")
    assert stopped in paths


def test_window_reads_only_given_paths(tmp_path):
    log = tmp_path / "live_1_a.jsonl"
    log.write_text(
        "\n".join(json.dumps(r) for r in [
            {"timestamp": "2026-11-29T10:00:00", "entry_id": "1", "monitor_id": "a"},
            {"timestamp": "2026-11-29T10:00:01", "entry_id": "2", "monitor_id": "b"},
        ]),
        encoding="utf-8",
    )

    selected, meta = live_insights.load_records_for_insights_with_meta([log], 20000, monitor_id="a")

    assert [r["entry_id"] for r in selected] == ["1"]
    assert meta["total_available"] == 1
    assert isinstance(meta["source_signature"], str)


def test_window_without_paths_returns_empty():
    selected, meta = live_insights.load_records_for_insights_with_meta([], 20000)
    assert selected == []
    assert meta["total_available"] == 0

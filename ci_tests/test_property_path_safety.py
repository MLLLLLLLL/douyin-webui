# coding: utf-8
"""任务/工作流 ID 与直播 monitor_id 的路径安全属性测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from dy_live import monitor_registry as registry
from dy_live.history_query import iter_history_records
from dy_live.log_store import _resolve_history_paths
from services.transcribe.models import is_safe_task_id, safe_task_dir
from services.transcribe.workflow_models import is_safe_workflow_id


@pytest.mark.parametrize(
    "value",
    ["C:foo", "C:/foo", "..", "../x", "a/b", "a\\b", ".", "", "a:b", " CON", "a b"],
)
def test_dangerous_ids_are_rejected(value):
    assert not is_safe_task_id(value)
    assert not is_safe_workflow_id(value)


@settings(max_examples=200, deadline=None)
@given(st.from_regex(r"[A-Za-z0-9][A-Za-z0-9._-]{0,60}", fullmatch=True))
def test_accepted_task_ids_stay_under_root(value):
    root = Path.cwd() / "safe-root"
    assert safe_task_dir(root, value).resolve().is_relative_to(root.resolve())


@settings(max_examples=200, deadline=None)
@given(st.from_regex(r"[A-Za-z0-9][A-Za-z0-9._-]{0,60}", fullmatch=True))
def test_accepted_workflow_ids_stay_under_root(value):
    root = Path.cwd() / "safe-root"
    assert (root / value).resolve().is_relative_to(root.resolve())


@pytest.mark.parametrize("value", ["*", "?", "..", "../x", "a/b", "a\\b", "[abc]", "", "a:b"])
def test_unsafe_monitor_ids_are_rejected(value):
    assert not registry.is_safe_monitor_id(value)


def test_glob_metacharacter_monitor_id_cannot_read_other_sessions(tmp_path, monkeypatch):
    (tmp_path / "live_roomA_aaa.jsonl").write_text('{"message_action": "消息"}\n', encoding="utf-8")
    (tmp_path / "live_roomB_bbb.jsonl").write_text('{"message_action": "消息"}\n', encoding="utf-8")
    monkeypatch.setattr(registry, "logs_dir", tmp_path)
    monkeypatch.setattr(registry, "monitors", {})
    monkeypatch.setattr(registry, "finalized_states", {})

    assert _resolve_history_paths("aaa") == [tmp_path / "live_roomA_aaa.jsonl"]
    assert _resolve_history_paths("*") == []
    assert list(iter_history_records("*")) == []
    assert list(iter_history_records("..")) == []

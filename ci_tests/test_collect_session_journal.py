# coding: utf-8
"""断点会话的事件日志：完成状态持久化不再依赖逐项整份重写。"""

from __future__ import annotations

import json

from utils.collect_session import (
    CollectSessionConfig,
    create_session,
    events_path,
    load_session,
    request_pause,
)


def _config() -> CollectSessionConfig:
    return CollectSessionConfig(mode="user", target="https://www.douyin.com/user/abc")


def test_completions_persist_through_journal_without_full_rewrite(tmp_path):
    session = create_session(tmp_path, _config(), "session-1")

    for index in range(50):
        assert session.mark_completed(str(index))

    # 会话 JSON 只在 create_session 时写过一次；完成状态由事件日志承载。
    data = json.loads(session.path.read_text(encoding="utf-8"))
    assert data["completed_ids"] == []

    loaded = load_session(tmp_path, "session-1")
    assert loaded is not None
    assert loaded.completed_ids == {str(index) for index in range(50)}
    assert loaded.completed_count == 50


def test_duplicate_completion_is_written_once(tmp_path):
    session = create_session(tmp_path, _config(), "session-1")

    assert session.mark_completed("a")
    assert not session.mark_completed("a")

    lines = events_path(tmp_path, "session-1").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert load_session(tmp_path, "session-1").completed_ids == {"a"}


def test_failed_ids_persist_through_journal(tmp_path):
    session = create_session(tmp_path, _config(), "session-1")

    session.mark_failed("bad-1")
    session.mark_failed("bad-2")
    session.mark_failed("bad-1")

    loaded = load_session(tmp_path, "session-1")
    assert loaded is not None
    assert loaded.failed_ids == {"bad-1", "bad-2"}


def test_corrupt_event_lines_are_ignored(tmp_path):
    session = create_session(tmp_path, _config(), "session-1")
    session.mark_completed("good")

    with events_path(tmp_path, "session-1").open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
        handle.write('{"kind": "completed"}\n')
        handle.write('{"kind": "unknown", "id": "x"}\n')

    loaded = load_session(tmp_path, "session-1")
    assert loaded is not None
    assert loaded.completed_ids == {"good"}


def test_external_pause_reload_keeps_journal_completions(tmp_path):
    session = create_session(tmp_path, _config(), "session-1")
    for index in range(10):
        session.mark_completed(str(index))

    assert request_pause(tmp_path, "session-1") is True
    assert session.is_pause_requested() is True
    assert session.completed_ids == {str(index) for index in range(10)}


def test_create_session_clears_previous_journal(tmp_path):
    session = create_session(tmp_path, _config(), "session-1")
    session.mark_completed("old")

    recreated = create_session(tmp_path, _config(), "session-1")

    assert recreated.completed_ids == set()
    assert not events_path(tmp_path, "session-1").exists()

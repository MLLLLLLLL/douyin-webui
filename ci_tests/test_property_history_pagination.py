# coding: utf-8
"""历史分页完备性：空 entry_id 不得让较旧记录永久截断。"""

from __future__ import annotations

import json

from dy_live import monitor_registry as registry
from dy_live.history_query import get_history_records, iter_history_records


def _write_log(tmp_path, count: int = 20):
    path = tmp_path / "live_room_m1.jsonl"
    records = []
    with path.open("w", encoding="utf-8") as handle:
        for index in range(count):
            record = {
                "timestamp": f"2026-01-01T00:00:{index:02d}",
                "message_action": "消息",
                "message_content": f"消息 {index}",
            }
            if index % 3:
                record["entry_id"] = f"e{index}"
            records.append(record)
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path, records


def test_pagination_with_missing_entry_ids_visits_every_record(tmp_path, monkeypatch):
    _, records = _write_log(tmp_path)
    monkeypatch.setattr(registry, "logs_dir", tmp_path)
    monkeypatch.setattr(registry, "monitors", {})
    monkeypatch.setattr(registry, "finalized_states", {})

    collected = []
    before = None
    for _ in range(len(records) + 5):
        page, next_before, has_more = get_history_records("m1", limit=3, before=before)
        if not page:
            break
        collected.extend(page)
        if not has_more:
            break
        before = next_before

    assert len(collected) == len(records)
    assert len({record["entry_id"] for record in collected}) == len(records)
    assert {record["message_content"] for record in collected} == {
        f"消息 {index}" for index in range(len(records))
    }


def test_streaming_export_keeps_missing_entry_id_records(tmp_path, monkeypatch):
    _, records = _write_log(tmp_path)
    monkeypatch.setattr(registry, "logs_dir", tmp_path)
    monkeypatch.setattr(registry, "monitors", {})
    monkeypatch.setattr(registry, "finalized_states", {})

    exported = list(iter_history_records("m1"))

    assert len(exported) == len(records)
    assert len({record["entry_id"] for record in exported}) == len(records)

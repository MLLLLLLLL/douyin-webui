"""真实 JSONL、渲染、落盘和 HTTP 下载回归，不启动直播或 ASR。"""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from dy_live import server
from dy_live import monitor_registry
from dy_live.transcript_writers import write_transcripts
from utils.auth import require_auth
from web_server import app


CHAT_TEXT = '弹幕中文，逗号,引号"测试"\n第二行弹幕'
VOICE_START = '第一场开头中文语音，逗号,与"引号"\n语音续行'
VOICE_LATE = "第一场一小时后的中文语音"
VOICE_SECOND = "第二场独立语音，不能串入第一场"
SYSTEM_TEXT = "转写引擎已就绪: cloud"
SILENCE_TEXT = "[噪音/静音已过滤]"


def download_name(response):
    return unquote(response.headers["content-disposition"].split("filename*=UTF-8''", 1)[1])


def record(monitor_id, index, action, text, **extra):
    return {
        "timestamp": f"2026-10-08T10:00:{index:02d}+08:00",
        "entry_id": f"{monitor_id}-{index}",
        "monitor_id": monitor_id,
        "room_name": "123",
        "message_action": action,
        "message_content": text,
        "line": f"[10:00:{index:02d}] [{action}] {text}",
        **extra,
    }


@pytest.fixture
def exported_sessions(tmp_path, monkeypatch):
    logs = tmp_path / "live_logs"
    logs.mkdir()
    monkeypatch.setattr(monitor_registry, "logs_dir", logs)
    for name in ("monitors", "finalized_states", "completed_transcript_files",
                 "draining", "finalizing_jobs"):
        monkeypatch.setattr(monitor_registry, name, {})
    from dy_live import log_store as live_log_store
    monkeypatch.setattr(live_log_store, "_log_handles", {})
    monkeypatch.setattr(live_log_store, "_log_path_locks", {})

    first = [
        record("first001", 0, "消息", CHAT_TEXT),
        record("first001", 1, "语音", VOICE_START, start_offset=0, duration=2,
               confidence=0.9, draft_flag=True, engine="cloud"),
        record("first001", 2, "语音", SYSTEM_TEXT),
        record("first001", 3, "语音", SILENCE_TEXT, start_offset=40, duration=20),
        record("first001", 4, "语音", VOICE_LATE, start_offset=3665, duration=2,
               confidence=0.9, draft_flag=True, engine="cloud"),
        record("first001", 5, "系统", "系统通知不能进入弹幕或文稿"),
    ]
    second = [record("second02", 0, "语音", VOICE_SECOND, start_offset=0, duration=2,
                     confidence=0.8, draft_flag=True, engine="cloud")]
    saved = {}
    for monitor_id, records in (("first001", first), ("second02", second)):
        log = logs / f"live_123_{monitor_id}.jsonl"
        log.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
                       encoding="utf-8")
        monitor_registry.finalized_states[monitor_id] = {
            "id": monitor_id, "live_id": "123", "log_path": log,
            # The live buffer may contain a duplicate of the persisted first
            # utterance; the real collector must de-duplicate it.
            "log_buffer": [item for item in records if item.get("start_offset") == 0],
        }
        speech = server.collect_transcript_records(monitor_id)
        saved[monitor_id] = {
            Path(path).suffix[1:]: Path(path)
            for path in write_transcripts(str(tmp_path / "sessions" / monitor_id), speech,
                                          {"room_name": "123", "date": "2026-10-08",
                                           "engine": "cloud", "mode": "realtime"})
        }
        monitor_registry.completed_transcript_files[monitor_id] = [str(path) for path in saved[monitor_id].values()]

    async def allow_auth():
        return True

    previous_override = app.dependency_overrides.get(require_auth)
    app.dependency_overrides[require_auth] = allow_auth
    client = TestClient(app, base_url="http://127.0.0.1")
    try:
        yield client, saved
    finally:
        client.close()
        if previous_override is None:
            app.dependency_overrides.pop(require_auth, None)
        else:
            app.dependency_overrides[require_auth] = previous_override


def test_history_chat_and_csv_preserve_chinese_quotes_and_newlines(exported_sessions):
    client, _saved = exported_sessions
    response = client.get("/api/live/history/first001/records?kind=chat")
    assert response.status_code == 200
    records = response.json()["data"]["logs"]
    assert len(records) == 1
    assert records[0]["message_action"] == "消息"
    assert records[0]["message_content"] == CHAT_TEXT
    exported = client.get("/api/live/history/first001/export?kind=chat")
    assert exported.status_code == 200
    assert download_name(exported) == "2026-10-08_10-00-00_123_弹幕_first001.csv"
    assert exported.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert len(rows) == 1
    assert rows[0]["消息内容"] == CHAT_TEXT
    assert rows[0]["消息动作"] == "消息"


@pytest.mark.parametrize("fmt", ["csv", "txt", "md"])
def test_realtime_export_filters_system_and_silence_and_keeps_hour_offset(exported_sessions, fmt):
    client, _saved = exported_sessions
    response = client.get(f"/api/live/transcript/first001/export?format={fmt}")
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    assert download_name(response) == f"2026-10-08_10-00-00_123_实时文稿_first001.{fmt}"
    text = response.content.decode("utf-8-sig")
    assert VOICE_LATE in text
    assert CHAT_TEXT not in text
    assert SYSTEM_TEXT not in text and SILENCE_TEXT not in text
    if fmt == "csv":
        assert response.content.startswith(b"\xef\xbb\xbf")
        rows = list(csv.DictReader(io.StringIO(text)))
        assert [row["文本"] for row in rows] == [VOICE_START, VOICE_LATE]
        assert [float(row["流内偏移(秒)"]) for row in rows] == [0, 3665]
    else:
        assert VOICE_START in text
        assert "[00:00]" in text and "[61:05]" in text
        assert "[01:05]" not in text


@pytest.mark.parametrize("fmt", ["txt", "md", "srt"])
def test_final_document_download_matches_written_file(exported_sessions, fmt):
    client, saved = exported_sessions
    response = client.get(f"/api/live/transcript/first001/download?format={fmt}")
    assert response.status_code == 200
    assert response.content == saved["first001"][fmt].read_bytes()
    assert download_name(response) == f"2026-10-08_10-00-00_123_最终文稿_first001.{fmt}"
    # FileResponse must preserve the exact stored bytes above; semantic text
    # checks accept Windows CRLF and Linux LF without changing production IO.
    text = response.content.decode("utf-8").replace("\r\n", "\n")
    assert VOICE_START in text and VOICE_LATE in text
    assert SYSTEM_TEXT not in text and SILENCE_TEXT not in text
    if fmt == "srt":
        assert "01:01:05,000 --> 01:01:07,000" in text
    else:
        assert "[61:05]" in text


def test_same_room_broadcast_documents_remain_separate(exported_sessions):
    client, saved = exported_sessions
    assert saved["first001"]["txt"] != saved["second02"]["txt"]
    first = client.get("/api/live/transcript/first001/download?format=txt")
    second = client.get("/api/live/transcript/second02/download?format=txt")
    assert first.status_code == second.status_code == 200
    assert VOICE_START in first.text.replace("\r\n", "\n") and VOICE_SECOND not in first.text
    assert VOICE_SECOND in second.text and VOICE_START not in second.text and VOICE_LATE not in second.text
    assert [item["message_content"] for item in server.collect_transcript_records("first001")] == [VOICE_START, VOICE_LATE]
    assert [item["message_content"] for item in server.collect_transcript_records("second02")] == [VOICE_SECOND]


@pytest.mark.parametrize("kind,label", [("all", "全部记录"), ("chat", "弹幕"),
                                         ("transcript", "语音转写"), ("product", "商品")])
def test_all_history_export_types_share_session_name(exported_sessions, kind, label):
    client, _saved = exported_sessions
    response = client.get(f"/api/live/history/first001/export?kind={kind}")
    assert response.status_code == 200
    assert download_name(response) == f"2026-10-08_10-00-00_123_{label}_first001.csv"


def test_log_download_and_auto_save_names_match(exported_sessions):
    client, _saved = exported_sessions
    response = client.post("/api/live/logs/export", json={"monitor_id": "first001"})
    assert response.status_code == 200
    saved = server.export_monitor_logs("first001")
    assert saved.name == download_name(response) == "2026-10-08_10-00-00_123_直播日志_first001.csv"
    assert response.content == saved.read_bytes()


def test_aggregate_and_monitor_list_have_export_time(exported_sessions, monkeypatch):
    client, _saved = exported_sessions
    aggregate = client.post("/api/live/logs/export")
    assert aggregate.status_code == 200
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_全部直播_直播日志.csv", download_name(aggregate))
    monkeypatch.setattr(server, "list_monitors", lambda: [{"id": "first001"}])
    monitors = client.get("/api/live/export")
    assert monitors.status_code == 200
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_全部直播_监控列表.csv", download_name(monitors))

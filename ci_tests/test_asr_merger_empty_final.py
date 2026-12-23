# coding: utf-8
"""T1：精转结果为空时，merger 必须保留粗转原文，不得整体改写为噪音占位符。"""

from __future__ import annotations

import json
from pathlib import Path

from services.asr.base import TranscriptSegment
from services.asr.merger import TranscriptMerger

NOISE = "[噪音/静音已过滤]"


def _draft(entry_id: str, start: float, text: str) -> dict:
    return {
        "timestamp": f"2026-09-11T10:00:{int(start):02d}",
        "entry_id": entry_id,
        "monitor_id": "m1",
        "message_action": "语音",
        "message_content": text,
        "start_offset": start,
        "duration": 2.0,
        "draft_flag": True,
        "engine": "sherpa",
    }


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )


def _read_voice(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    voice = [r for r in rows if r.get("message_action") == "语音"]
    return sorted(voice, key=lambda r: r["start_offset"])


def _three_drafts(tmp_path: Path) -> Path:
    jsonl = tmp_path / "live_m1.jsonl"
    _write_jsonl(jsonl, [
        _draft("d1", 0.0, "第一句粗转"),
        _draft("d2", 2.0, "第二句粗转"),
        _draft("d3", 4.0, "第三句粗转"),
    ])
    return jsonl


def test_empty_final_keeps_all_drafts_untouched(tmp_path):
    jsonl = _three_drafts(tmp_path)
    before = jsonl.read_bytes()

    result = TranscriptMerger.merge(str(jsonl), "m1", [], 0.0, engine_name="sherpa_final")

    assert result == {"matched": 0, "appended": 0, "filtered": 0}
    voice = _read_voice(jsonl)
    assert [r["message_content"] for r in voice] == ["第一句粗转", "第二句粗转", "第三句粗转"]
    assert all(r["draft_flag"] is True for r in voice)
    assert all("updated_at" not in r for r in voice)
    # 没有精转结果时不改写文件（字节级一致）
    assert jsonl.read_bytes() == before


def test_blank_text_final_segments_are_treated_as_empty(tmp_path):
    # 精转段全是空白文本 → 与"没有精转结果"同语义，同样不得标噪音
    jsonl = _three_drafts(tmp_path)
    final = [TranscriptSegment(start=0.0, end=6.0, text="   ")]

    result = TranscriptMerger.merge(str(jsonl), "m1", final, 0.0, engine_name="sherpa_final")

    assert result["filtered"] == 0
    assert [r["message_content"] for r in _read_voice(jsonl)] == ["第一句粗转", "第二句粗转", "第三句粗转"]


def test_partial_final_marks_only_unmatched_drafts_as_noise(tmp_path):
    # 现有语义回归保护：精转覆盖 d2（IoU=1.0 > 0.3 阈值）→ d2 替换为精转文本，
    # 未被覆盖的 d1/d3 标为噪音，三条 draft_flag 均置 False 并带 updated_at
    jsonl = _three_drafts(tmp_path)
    final = [TranscriptSegment(start=2.0, end=4.0, text="第二句精转", confidence=0.9)]

    result = TranscriptMerger.merge(str(jsonl), "m1", final, 0.0, engine_name="sherpa_final")

    assert result == {"matched": 1, "appended": 0, "filtered": 2}
    voice = _read_voice(jsonl)
    assert voice[1]["message_content"] == "第二句精转"
    assert voice[1]["engine"] == "sherpa_final"
    assert voice[1]["confidence"] == 0.9
    assert voice[0]["message_content"] == NOISE
    assert voice[2]["message_content"] == NOISE
    assert all(r["draft_flag"] is False for r in voice)
    assert all(r["updated_at"] for r in voice)

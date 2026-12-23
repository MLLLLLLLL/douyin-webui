# coding: utf-8
"""T3：同一 task_id 重跑（interrupted 子任务复用 ID）时不得把上一轮 records.jsonl 追加成重复文稿。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from services.transcribe import runner
from services.transcribe.models import TranscribeTask
from services.transcribe.store import TranscribeTaskStore


class _Seg:
    def __init__(self, start: float, end: float, text: str):
        self.start, self.end, self.text = start, end, text


class FakeEngine:
    def __init__(self, segments):
        self.segments = segments
        self.calls = 0

    def transcribe_file(self, path, high_precision=True, **kwargs):
        self.calls += 1
        return iter(self.segments)

    def close(self):
        pass


def _make_task(task_id: str) -> TranscribeTask:
    t = TranscribeTask(task_id=task_id, status="pending")
    t.created_at = t.updated_at = "2026-09-11T00:00:00+08:00"
    t.resolved_path = "E:/media/a.mp4"
    t.media_duration_sec = 10.0
    t.source = {"type": "path", "display_name": "a.mp4"}
    return t


def _patch_media(monkeypatch, engine: FakeEngine) -> None:
    """mock runner 命名空间中的 media_tools 与 engine_factory 引用。"""

    def fake_extract_audio(input_path, output_path, progress_cb=None, cancel_event=None,
                           duration=None, register_proc=None):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"\x00" * 100)
        if progress_cb is not None:
            progress_cb(1.0)

    monkeypatch.setattr(runner, "extract_audio", fake_extract_audio)
    monkeypatch.setattr(runner, "probe_media", lambda path: {"duration": 10.0})
    monkeypatch.setattr(runner, "estimate_wav_bytes", lambda duration: 1000)
    monkeypatch.setattr(runner, "resolve_engine", lambda requested, whisper_model=None: ("fake", engine))


def _read_records(store: TranscribeTaskStore, task_id: str) -> list[dict]:
    path = Path(store.root) / task_id / "records.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_rerun_same_task_id_does_not_duplicate_records(tmp_path, monkeypatch):
    store = TranscribeTaskStore(root=tmp_path)
    engine = FakeEngine([_Seg(0.0, 2.0, "你好"), _Seg(2.0, 4.0, "世界")])
    _patch_media(monkeypatch, engine)
    store.create_task(_make_task("t_rerun"))

    runner.run_task("t_rerun", threading.Event(), store)
    assert store.get_task("t_rerun").status == "done"

    # 模拟 workflow_runner._dispatch 对 interrupted 子任务的处理：同一 task_id 直接改回 pending 重新入队
    store.update("t_rerun", status="pending", finished_at=None, error=None)
    runner.run_task("t_rerun", threading.Event(), store)

    t = store.get_task("t_rerun")
    assert t.status == "done"
    assert engine.calls == 2
    rows = _read_records(store, "t_rerun")
    assert len(rows) == 2                                # 仅本轮 2 条，而不是 4 条
    assert [r["index"] for r in rows] == [1, 2]          # index 从 1 开始
    starts = [r["start_sec"] for r in rows]
    assert starts == sorted(starts) and len(set(starts)) == len(starts)  # 时间单调、不回退
    assert t.records_count == 2
    srt = (Path(store.root) / "t_rerun" / "transcript.srt").read_text(encoding="utf-8")
    assert srt.count("-->") == 2                         # 导出文稿同样只有本轮 2 句


def test_cancel_clears_records_count_with_removed_records(tmp_path):
    store = TranscribeTaskStore(root=tmp_path)
    store.create_task(_make_task("t_cancel"))
    store.update("t_cancel", status="transcribing", records_count=7)
    work_dir = tmp_path / "t_cancel"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "records.jsonl").write_text('{"index": 1}\n', encoding="utf-8")

    runner._mark_cancelled(store, "t_cancel")

    task = store.get_task("t_cancel")
    assert task.status == "cancelled"
    assert task.records_count == 0
    assert not (work_dir / "records.jsonl").exists()


def test_stale_outputs_from_interrupted_run_are_discarded(tmp_path, monkeypatch):
    store = TranscribeTaskStore(root=tmp_path)
    engine = FakeEngine([_Seg(0.0, 2.0, "新一轮")])
    _patch_media(monkeypatch, engine)
    store.create_task(_make_task("t_wf_resume"))
    # 上一轮在 transcribing/exporting 阶段被中断留下的残留产物
    d = tmp_path / "t_wf_resume"
    d.mkdir(parents=True, exist_ok=True)
    (d / "records.jsonl").write_text(
        json.dumps({"index": 1, "start_sec": 0.0, "end_sec": 2.0, "text": "上一轮残留"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (d / "transcript.txt").write_text("[00:00:00] 上一轮残留\n", encoding="utf-8")

    runner.run_task("t_wf_resume", threading.Event(), store)

    assert store.get_task("t_wf_resume").status == "done"
    assert [r["text"] for r in _read_records(store, "t_wf_resume")] == ["新一轮"]
    assert "上一轮残留" not in (d / "transcript.txt").read_text(encoding="utf-8")

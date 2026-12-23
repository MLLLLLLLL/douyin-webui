"""ASR shutdown ordering and crash-safe rotated-log compaction."""

import json
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dy_live import server
from dy_live import monitor_registry
from services.asr.base import ChunkInfo, TranscriptSegment
from services.asr.config import ASRConfig
from services.asr.merger import TranscriptMerger
from services.asr.pipeline import TranscriptionPipeline


def _live():
    live = object.__new__(server.DouyinLive)
    live.enable_transcribe = True
    live._audio_stop_event = threading.Event()
    live._audio_thread = None
    live._pipeline = None
    live._chunk_queue = queue.Queue()
    live._asr_diag = {}
    live._asr_error_lock = threading.RLock()
    live._transcribe_status = "transcribing"
    live._log = Mock()
    live._finalize_lock = threading.Lock()
    live._finalize_started = False
    live._transcript_files = []
    return live


def _chunk(index):
    return ChunkInfo(index, "unused.wav", 1000 + index, index, 1)


def test_cloud_live_finalize_drains_results(monkeypatch, tmp_path):
    live = _live()
    log_path = tmp_path / "live_123_test.jsonl"
    buffer = []
    info = {"live_obj": live, "log_path": log_path, "log_buffer": buffer}
    monkeypatch.setattr(monitor_registry, "monitors", {"test": info})
    monkeypatch.setattr(monitor_registry, "finalized_states", {})
    monkeypatch.setattr(server, "_save_monitors", Mock())
    entered, release, finalized = threading.Event(), threading.Event(), threading.Event()
    live.stop = Mock()
    live._run_final_transcribe = lambda *_: finalized.set()

    def transcribe(chunk):
        if chunk.index == 0:
            entered.set()
            assert release.wait(3)
        return [TranscriptSegment(0, 1, f"text-{chunk.index}")]

    engine = SimpleNamespace(name="fake-cloud", transcribe_chunk=transcribe)
    live._pipeline = TranscriptionPipeline(live._chunk_queue, engine,
        lambda record: server._store_monitor_record("test", log_path, buffer, record), 1000, ASRConfig())
    live._chunk_queue.put(_chunk(0))
    live._pipeline.start()
    assert entered.wait(3)

    def producer():
        assert live._audio_stop_event.wait(3)
        live._chunk_queue.put(_chunk(1))
        release.set()

    live._audio_thread = threading.Thread(target=producer)
    live._audio_thread.start()
    snapshots = []

    def export(_):
        snapshots.append(log_path.read_text(encoding="utf-8"))
        return None

    monkeypatch.setattr(server, "export_monitor_logs", export)
    try:
        server._finalize_monitor("test", "removed")
        assert finalized.wait(3)
        assert not live._pipeline.is_alive()
        assert not live._audio_thread.is_alive()
        assert live._asr_diag["drained"] is True
        assert [record["message_content"] for record in buffer] == ["text-0", "text-1"]
        assert len(snapshots[0].splitlines()) == 2
        assert not server._store_monitor_record("test", log_path, buffer, {"message_content": "late"})
    finally:
        release.set()
        live._audio_stop_event.set()
        live._pipeline.stop()
        live._pipeline.join(3)
        live._audio_thread.join(3)
        server._close_log_handle(log_path)


def test_live_drain_timeout_never_reports_done(monkeypatch):
    live = _live()
    live._pipeline = SimpleNamespace(stop=Mock(), join=Mock(), is_alive=lambda: True)
    live._chunk_queue.put(_chunk(0))
    assert not live._drain_transcription(audio_timeout=0, pipeline_timeout=0)
    assert live._asr_diag["pending_chunks"] == 1
    assert live._asr_diag["asr_still_running"] is True
    assert live._transcribe_status == "error"
    monkeypatch.setattr(server, "export_monitor_logs", Mock(return_value=None))
    monkeypatch.setattr(server, "_save_monitors", Mock())
    live._run_final_transcribe("test")
    assert live._transcribe_status == "error"


def test_stopped_pipeline_drains_entire_queue():
    chunks = queue.Queue()
    for i in range(6):
        chunks.put(_chunk(i))
    records = []
    engine = SimpleNamespace(name="fake", transcribe_chunk=lambda chunk: [TranscriptSegment(0, 1, str(chunk.index))])
    pipeline = TranscriptionPipeline(chunks, engine, records.append, 1000, ASRConfig())
    pipeline.stop()
    pipeline.start()
    pipeline.join(3)
    assert not pipeline.is_alive()
    assert [record["message_content"] for record in records] == [str(i) for i in range(6)]


def _write(path, index):
    record = {"timestamp": f"2026-09-16T10:00:0{index}", "entry_id": f"voice-{index}",
              "monitor_id": "test", "message_action": "语音", "message_content": f"draft-{index}",
              "start_offset": index, "duration": 1, "draft_flag": True}
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.mark.parametrize("empty", [False, True])
def test_live_merger_includes_rotated_segments(monkeypatch, tmp_path, empty):
    main = tmp_path / "live_123_test.jsonl"
    archive = tmp_path / "live_123_test.jsonl.20260916_100000"
    _write(archive, 0)
    _write(main, 1)
    original = (archive.read_bytes(), main.read_bytes())
    segments = [] if empty else [TranscriptSegment(i, i + 1, f"final-{i}") for i in range(2)]
    TranscriptMerger.merge(str(main), "test", segments, 0, source_paths=server._log_segments(main))
    # Archived copies deliberately remain, including across another merge/restart.
    assert archive.exists()
    if empty:
        assert original == (archive.read_bytes(), main.read_bytes())
    else:
        assert server._log_segments(main) == [main]
        TranscriptMerger.merge(str(main), "test", segments, 0, source_paths=server._log_segments(main))
        assert server._log_segments(main) == [main]
    monkeypatch.setattr(monitor_registry, "logs_dir", tmp_path)
    records = list(server.iter_history_records("test"))
    assert len(records) == 2
    assert [row["message_content"] for row in records] == [f"{'draft' if empty else 'final'}-{i}" for i in range(2)]


def test_merge_failure_keeps_original_files(monkeypatch, tmp_path):
    from pathlib import Path
    main = tmp_path / "live_123_test.jsonl"
    archive = tmp_path / "live_123_test.jsonl.20260916_100000"
    _write(main, 1)
    _write(archive, 0)
    original = (main.read_bytes(), archive.read_bytes())
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("disk unavailable")))
    with pytest.raises(OSError):
        TranscriptMerger.merge(str(main), "test", [TranscriptSegment(0, 1, "final")], 0,
                               source_paths=server._log_segments(main))
    assert original == (main.read_bytes(), archive.read_bytes())
    assert server._log_segments(main) == [archive, main]

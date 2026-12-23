"""Cloud live audio is temporary; cleanup preserves transcripts and active reads."""

import json
import queue
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dy_live import server
from dy_live import monitor_registry
from dy_live.audio_capture import AudioCapturer, cleanup_audio_files
from services.asr.base import ChunkInfo, TranscriptSegment
from services.asr.config import ASRConfig
from services.asr.pipeline import TranscriptionPipeline


def _live(audio_dir):
    live = server.DouyinLive("123", SimpleNamespace(cookie_str=""),
                             enable_transcribe=True, asr_engine="cloud", monitor_id="test")
    live._audio_dir = str(audio_dir)
    live._asr_mode = "cloud"
    live._log = Mock()
    return live


def _chunk(path, index=0):
    return ChunkInfo(index, str(path), 1000 + index, index, 1)


@pytest.mark.parametrize("write_full_audio", [False, True])
def test_capture_can_skip_full_recording(tmp_path, write_full_audio):
    chunks = queue.Queue()
    capturer = AudioCapturer("https://example.invalid/live", str(tmp_path), chunks,
                            write_full_audio=write_full_audio)
    capturer._save_chunk(b"\0" * 32000, 1.0)
    assert Path(chunks.get_nowait().path).is_file()
    assert capturer.full_pcm_path.exists() is write_full_audio
    if write_full_audio:
        assert capturer.full_pcm_path.stat().st_size == 32000


@pytest.mark.parametrize("fails", [False, True])
def test_pipeline_releases_audio_after_recognition(tmp_path, fails):
    path = tmp_path / "chunk_0000.wav"
    path.write_bytes(b"audio")
    chunks = queue.Queue()
    chunks.put(_chunk(path))
    records = []

    def recognize(chunk):
        assert Path(chunk.path).read_bytes() == b"audio"
        if fails:
            raise RuntimeError("provider unavailable")
        return [TranscriptSegment(0, 1, "文字保留")]

    pipeline = TranscriptionPipeline(chunks, SimpleNamespace(name="cloud", transcribe_chunk=recognize),
        records.append, 1000, ASRConfig(), release_chunk=lambda chunk: cleanup_audio_files(tmp_path, chunk.path))
    pipeline.stop()
    pipeline.start()
    pipeline.join(3)
    assert not pipeline.is_alive()
    assert not path.exists()
    assert [record["message_content"] for record in records] == ([] if fails else ["文字保留"])


def test_overload_releases_all_discarded_audio(tmp_path):
    chunks = queue.Queue()
    paths = []
    for index in range(6):
        path = tmp_path / f"chunk_{index:04d}.wav"
        path.write_bytes(b"audio")
        paths.append(path)
        chunks.put(_chunk(path, index))
    records = []

    def recognize(chunk):
        assert Path(chunk.path).exists()
        pipeline.stop()
        return [TranscriptSegment(0, 1, str(chunk.index))]

    pipeline = TranscriptionPipeline(chunks, SimpleNamespace(name="cloud", transcribe_chunk=recognize),
        records.append, 1000, ASRConfig(), release_chunk=lambda chunk: cleanup_audio_files(tmp_path, chunk.path))
    pipeline.start()
    pipeline.join(3)
    assert not pipeline.is_alive()
    assert [record["message_content"] for record in records] == ["5"]
    assert all(not path.exists() for path in paths)


def test_cleanup_preserves_other_files_and_rejects_external_path(tmp_path):
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    for name in ("chunk_0000.wav", "full_audio.pcm", "full_audio.wav", "full_audio.wav.tmp"):
        (audio_dir / name).write_bytes(b"audio")
    transcript = audio_dir / "transcript.txt"
    transcript.write_text("保留文字", encoding="utf-8")
    nested = audio_dir / "other"
    nested.mkdir()
    (nested / "chunk_0001.wav").write_bytes(b"other")
    external = tmp_path / "chunk_0002.wav"
    external.write_bytes(b"other session")
    with pytest.raises(ValueError, match="当前场次"):
        cleanup_audio_files(audio_dir, external)
    assert cleanup_audio_files(audio_dir) == 4
    assert transcript.read_text(encoding="utf-8") == "保留文字"
    assert external.read_bytes() == b"other session"
    assert (nested / "chunk_0001.wav").exists()


def test_cleanup_rejects_linked_directory(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    file = target / "chunk_0000.wav"
    file.write_bytes(b"other session")
    link = tmp_path / "audio"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable on this host")
    with pytest.raises(ValueError, match="链接"):
        cleanup_audio_files(link)
    assert file.read_bytes() == b"other session"


@pytest.mark.parametrize("reason", ["offline", "removed", "run_exception:network"])
def test_cloud_finalize_preserves_all_text_and_cleans_audio(monkeypatch, tmp_path, reason):
    audio_dir = tmp_path / "123_test" / "audio"
    audio_dir.mkdir(parents=True)
    (audio_dir / "chunk_0000.wav").write_bytes(b"audio")
    (audio_dir / "full_audio.pcm").write_bytes(b"legacy audio")
    log_path = tmp_path / "live_123_test.jsonl"
    archive = tmp_path / "live_123_test.jsonl.20261006_100000"
    for index, path in enumerate((archive, log_path)):
        path.write_text(json.dumps({"message_action": "语音", "message_content": f"文字{index}",
            "start_offset": index, "duration": 1, "timestamp": "2026-10-06T10:00:00"},
            ensure_ascii=False) + "\n", encoding="utf-8")
    live = _live(audio_dir)
    info = {"live_obj": live, "log_path": log_path, "log_buffer": [], "live_id": "123"}
    monkeypatch.setattr(monitor_registry, "monitors", {"test": info})
    monkeypatch.setattr(monitor_registry, "finalized_states", {})
    monkeypatch.setattr(monitor_registry, "completed_transcript_files", {})
    monkeypatch.setattr(server, "_save_monitors", Mock())
    monkeypatch.setattr(server, "export_monitor_logs", Mock(return_value=None))
    monkeypatch.setattr(server, "LocalWhisperEngine", Mock(side_effect=AssertionError("No local model")))
    finished = threading.Event()
    finalize = live._run_final_transcribe

    def run_final(*args):
        try:
            finalize(*args)
        finally:
            finished.set()

    live._run_final_transcribe = run_final
    try:
        server._finalize_monitor("test", reason)
        assert finished.wait(3)
        assert live._transcribe_status == "done"
        assert not audio_dir.exists()
        assert log_path.exists() and archive.exists()
        text = (audio_dir.parent / "transcript.txt").read_text(encoding="utf-8")
        assert "文字0" in text and "文字1" in text
        assert len(live._transcript_files) == 3
        assert monitor_registry.finalized_states["test"]["asr_diag"]["audio_cleaned"] is True
    finally:
        server._close_log_handle(log_path)


def test_cleanup_waits_for_both_audio_workers(monkeypatch, tmp_path):
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    path = audio_dir / "chunk_0000.wav"
    path.write_bytes(b"audio")
    live = _live(audio_dir)
    releases = [threading.Event(), threading.Event()]
    entered = [threading.Event(), threading.Event()]

    def worker(index):
        entered[index].set()
        assert releases[index].wait(3)
        assert path.read_bytes() == b"audio"

    live._audio_thread = threading.Thread(target=worker, args=(0,))
    live._pipeline = threading.Thread(target=worker, args=(1,))
    monkeypatch.setattr(monitor_registry, "finalized_states", {"test": {}})
    saved = threading.Event()
    monkeypatch.setattr(server, "_save_monitors", lambda: saved.set())
    for thread in (live._audio_thread, live._pipeline):
        thread.start()
    try:
        assert all(event.wait(3) for event in entered)
        live._cleanup_cloud_audio("test")
        assert live._asr_diag["audio_cleanup_pending"] is True
        assert path.exists()
        releases[0].set()
        live._audio_thread.join(3)
        assert path.exists()  # The recognizer is still reading this file.
        releases[1].set()
        assert saved.wait(3)
        assert not audio_dir.exists()
        assert live._asr_diag["audio_cleanup_pending"] is False
        assert live._asr_diag["audio_cleaned"] is True
    finally:
        for event in releases:
            event.set()
        live._audio_thread.join(3)
        live._pipeline.join(3)


def test_local_audio_is_kept_for_final_recognition(tmp_path):
    path = tmp_path / "chunk_0000.wav"
    path.write_bytes(b"audio")
    live = _live(tmp_path)
    live._asr_mode = "local"
    live.asr_engine = "local"
    live._cleanup_cloud_audio("test")
    assert path.exists()

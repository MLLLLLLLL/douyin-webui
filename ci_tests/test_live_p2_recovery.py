"""Late export failures must finish cleanup; custom audio recovery must survive restart."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dy_live import audio_capture, server
from dy_live import monitor_registry
from dy_live import monitor_lifecycle
from services.asr.base import ChunkInfo, TranscriptSegment
from services.asr.config import ASRConfig
from services.asr.pipeline import TranscriptionPipeline


@pytest.fixture
def session(monkeypatch, tmp_path):
    audio = tmp_path / "123_test" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "test")
    wav = audio / "chunk_0000.wav"
    wav.write_bytes(b"pending audio")
    log = tmp_path / "live_123_test.jsonl"
    log.write_text(json.dumps({"message_action": "语音", "message_content": "early text",
        "start_offset": 0, "duration": 1, "timestamp": "2026-10-06T10:00:00"}) + "\n", encoding="utf-8")
    item = server.DouyinLive("123", SimpleNamespace(cookie_str=""),
                            enable_transcribe=True, asr_engine="cloud", monitor_id="test")
    item._audio_dir = str(audio)
    item._asr_mode = "cloud"
    item._transcribe_status = "transcribing"
    item._log = Mock()
    item.stop = Mock()
    monkeypatch.setattr(monitor_registry, "monitors", {"test": {"live_obj": item, "log_path": log,
        "log_buffer": [], "live_id": "123", "room_url": "https://live.douyin.com/123"}})
    for name in ("draining", "finalizing_jobs", "finalized_states", "completed_transcript_files"):
        monkeypatch.setattr(monitor_registry, name, {})
    # Permit running the regressions against the version before the recovery map exists.
    monkeypatch.setattr(monitor_registry, "pending_audio_cleanup", {}, raising=False)
    monkeypatch.setattr(monitor_lifecycle, "_monitors_save_failures", 0)
    monkeypatch.setattr(monitor_lifecycle, "_monitors_save_failed", False)
    monkeypatch.setattr(monitor_registry, "state_path", tmp_path / "state.json")
    monkeypatch.setattr(monitor_registry, "logs_dir", tmp_path)
    monkeypatch.setattr(monitor_lifecycle, "_get_runtime_root", lambda: tmp_path / "runtime")
    monkeypatch.setattr(server, "_RETENTION_AUDIT_PATH", None)
    monkeypatch.delenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", raising=False)
    yield item, audio, log
    item._audio_stop_event.set()
    if item._pipeline is not None:
        item._pipeline.stop()
    for name in ("_audio_thread", "_pipeline", "_final_thread", "_cleanup_thread"):
        worker = getattr(item, name, None)
        if worker is not None and worker.ident is not None:
            worker.join(5)
    server._close_log_handle(log)


def start_late_recognition(item, audio, log):
    entered, release = threading.Event(), threading.Event()
    def recognize(_):
        entered.set()
        assert release.wait(8)
        return [TranscriptSegment(0, 1, "late text")]
    item._chunk_queue.put(ChunkInfo(0, str(audio / "chunk_0000.wav"), 1000, 1, 1))
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=recognize),
        lambda r: server._store_monitor_record("test", log, [], r), 1000, ASRConfig(),
        release_chunk=item._release_audio_chunk, on_event=item._on_pipeline_event)
    drain = item._drain_transcription
    item._drain_transcription = lambda: drain(audio_timeout=0, pipeline_timeout=0.01)
    item._pipeline.start()
    assert entered.wait(3)
    return release


def test_late_csv_waits_for_running_final_export_and_finishes_cleanup(monkeypatch, session, tmp_path):
    item, audio, log = session
    release = start_late_recognition(item, audio, log)
    csv_entered, csv_release, cleanup_ready, cleanup_entered = [threading.Event() for _ in range(4)]
    original_iter, original_close, original_write = (server.iter_persisted_monitor_logs,
        server._close_log_handle, item._write_live_transcripts)
    def blocked_iter(*args, **kwargs):
        rows = list(original_iter(*args, **kwargs))
        if threading.current_thread() is item._final_thread:
            csv_entered.set()
            assert csv_release.wait(8)
        if threading.current_thread() is item._cleanup_thread:
            cleanup_entered.set()
        yield from rows
    def wait_for_export(path):
        if threading.current_thread() is threading.main_thread():
            assert csv_entered.wait(5)
        original_close(path)
    def write_and_signal(*args):
        original_write(*args)
        if threading.current_thread() is item._cleanup_thread:
            cleanup_ready.set()
    monkeypatch.setattr(server, "iter_persisted_monitor_logs", blocked_iter)
    monkeypatch.setattr(server, "_close_log_handle", wait_for_export)
    monkeypatch.setattr(item, "_write_live_transcripts", write_and_signal)
    try:
        server._finalize_monitor("test", "removed")
        release.set()
        item._pipeline.join(3)
        assert cleanup_ready.wait(3)
        assert not cleanup_entered.wait(0.1), "late export bypassed the still-running export"
        csv_release.set()
        item._final_thread.join(3)
        item._cleanup_thread.join(3)
        assert not item._final_thread.is_alive() and not item._cleanup_thread.is_alive()
        assert item._transcribe_status == monitor_registry.finalized_states["test"]["transcribe_status"] == "done"
        assert not audio.exists() and not monitor_registry.finalizing_jobs
        csv = next((tmp_path / "exports").glob("*.csv")).read_text(encoding="utf-8-sig")
        assert "early text" in csv and "late text" in csv
        assert "late text" in (audio.parent / "transcript.txt").read_text(encoding="utf-8")
        assert not list((tmp_path / "exports").glob("*.tmp"))
    finally:
        release.set()
        csv_release.set()
        monkeypatch.setattr(server, "_close_log_handle", original_close)


@pytest.mark.parametrize("failure", ["csv", "transcript"])
def test_failed_late_export_still_cleans_audio_and_reports_terminal_error(monkeypatch, session, failure):
    item, audio, log = session
    release = start_late_recognition(item, audio, log)
    original_export, original_write = server.export_monitor_logs, item._write_live_transcripts
    def fail_csv(*args, **kwargs):
        if failure == "csv" and threading.current_thread() is item._cleanup_thread:
            raise OSError("late CSV failed")
        return original_export(*args, **kwargs)
    def fail_transcript(*args, **kwargs):
        if failure == "transcript" and threading.current_thread() is item._cleanup_thread:
            raise OSError("late transcript failed")
        return original_write(*args, **kwargs)
    monkeypatch.setattr(server, "export_monitor_logs", fail_csv)
    monkeypatch.setattr(item, "_write_live_transcripts", fail_transcript)
    try:
        server._finalize_monitor("test", "removed")
        item._final_thread.join(3)
        release.set()
        item._pipeline.join(3)
        item._cleanup_thread.join(3)
        assert not item._cleanup_thread.is_alive() and not audio.exists()
        assert "late text" in log.read_text(encoding="utf-8")
        state = monitor_registry.finalized_states["test"]
        assert item._transcribe_status == state["transcribe_status"] == "error"
        assert state["asr_diag"]["error_code"] == "final_export_failed"
        assert "failed" in state["asr_diag"]["final_export_error"]
        assert state["asr_diag"]["audio_cleaned"] and not monitor_registry.finalizing_jobs
    finally:
        release.set()


def test_failed_final_csv_preserves_text_and_reports_error(monkeypatch, session):
    item, audio, _ = session
    monkeypatch.setattr(server, "export_monitor_logs", Mock(side_effect=OSError("CSV failed")))
    server._finalize_monitor("test", "removed")
    item._final_thread.join(3)
    assert not item._final_thread.is_alive() and not audio.exists()
    assert item._transcribe_status == "error"
    assert monitor_registry.finalized_states["test"]["asr_diag"]["error_code"] == "final_export_failed"
    assert "early text" in Path(server.get_transcript_file("test")).read_text(encoding="utf-8")


def test_failed_csv_replace_keeps_previous_export_and_removes_temporary_file(monkeypatch, session, tmp_path):
    _, _, log = session
    destination = server.export_monitor_logs("test")
    previous = destination.read_bytes()
    log.write_text(log.read_text(encoding="utf-8") + json.dumps({"message_action": "语音",
        "message_content": "late text", "start_offset": 1, "duration": 1}) + "\n", encoding="utf-8")
    replace = Path.replace
    def fail_csv_replace(path, target):
        if Path(target) == destination:
            raise OSError("CSV replace failed")
        return replace(path, target)
    monkeypatch.setattr(Path, "replace", fail_csv_replace)
    with pytest.raises(OSError, match="CSV replace failed"):
        server.export_monitor_logs("test")
    assert destination.read_bytes() == previous
    assert not list((tmp_path / "exports").glob("*.tmp"))


@pytest.mark.parametrize("has_text", [False, True])
def test_failed_custom_audio_cleanup_is_retried_across_restarts(monkeypatch, session, tmp_path, has_text):
    _, audio, _ = session
    monitor_registry.monitors.clear()
    text = audio.parent / "transcript.txt"
    if has_text:
        text.write_text("saved text", encoding="utf-8")
    state = monitor_registry.state_path
    state.write_text(json.dumps([{"id": "test", "output_dir": str(tmp_path),
        "audio_dir": str(audio), "asr_mode": "cloud",
        "transcript_files": [str(text)] if has_text else []}]), encoding="utf-8")
    cleanup = audio_capture.cleanup_marked_cloud_audio
    monkeypatch.setattr(server, "cleanup_marked_cloud_audio", Mock(side_effect=PermissionError("audio busy")))
    for _ in range(2):
        monitor_registry.completed_transcript_files.clear()
        monitor_registry.pending_audio_cleanup.clear()
        server.cleanup_monitors_on_startup()
        server._save_monitors()  # A later save must not erase the recovery metadata either.
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert any(row.get("output_dir") == str(tmp_path) and row.get("audio_dir") == str(audio) for row in saved)
        assert (audio / "chunk_0000.wav").exists()
    monitor_registry.completed_transcript_files.clear()
    monitor_registry.pending_audio_cleanup.clear()
    retry = Mock(wraps=cleanup)
    monkeypatch.setattr(server, "cleanup_marked_cloud_audio", retry)
    server.cleanup_monitors_on_startup()
    assert retry.call_count == 1 and not audio.exists()
    assert not monitor_registry.pending_audio_cleanup
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert not any(row.get("audio_cleanup_pending") for row in saved)
    assert bool(server.get_transcript_file("test")) is has_text


def test_unreadable_custom_root_keeps_recovery_until_it_can_be_scanned(monkeypatch, session, tmp_path):
    _, audio, _ = session
    monitor_registry.monitors.clear()
    state = monitor_registry.state_path
    state.write_text(json.dumps([{"id": "test", "output_dir": str(tmp_path),
        "audio_dir": str(audio), "asr_mode": "cloud"}]), encoding="utf-8")
    original_iterdir = Path.iterdir
    def unreadable(path):
        if path == tmp_path:
            raise PermissionError("root temporarily unreadable")
        return original_iterdir(path)
    monkeypatch.setattr(Path, "iterdir", unreadable)
    server.cleanup_monitors_on_startup()
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert any(row.get("output_dir") == str(tmp_path) for row in saved)
    monitor_registry.pending_audio_cleanup.clear()
    monkeypatch.setattr(Path, "iterdir", original_iterdir)
    server.cleanup_monitors_on_startup()
    assert not audio.exists() and not monitor_registry.pending_audio_cleanup


def test_failed_recovery_save_keeps_original_custom_root_for_next_start(monkeypatch, session, tmp_path):
    _, audio, _ = session
    monitor_registry.monitors.clear()
    state = monitor_registry.state_path
    original = json.dumps([{"id": "test", "output_dir": str(tmp_path),
        "audio_dir": str(audio), "asr_mode": "cloud", "status": "running"}])
    state.write_text(original, encoding="utf-8")
    with monkeypatch.context() as failure:
        failure.setattr(server, "cleanup_marked_cloud_audio", Mock(side_effect=PermissionError("audio busy")))
        failure.setattr(Path, "replace", Mock(side_effect=OSError("state unavailable")))
        server.cleanup_monitors_on_startup()
    assert state.read_text(encoding="utf-8") == original
    monitor_registry.pending_audio_cleanup.clear()
    server.cleanup_monitors_on_startup()
    assert not audio.exists() and not monitor_registry.pending_audio_cleanup
    assert json.loads(state.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("has_text", [False, True])
@pytest.mark.parametrize("failure", ["resolution", "policy"])
def test_rejected_custom_root_keeps_recovery_until_validation_succeeds(monkeypatch, session, tmp_path, has_text, failure):
    _, audio, _ = session
    monitor_registry.monitors.clear()
    text = audio.parent / "transcript.txt"
    if has_text:
        text.write_text("saved text", encoding="utf-8")
    state = monitor_registry.state_path
    state.write_text(json.dumps([{"id": "test", "output_dir": str(tmp_path),
        "audio_dir": str(audio), "asr_mode": "cloud",
        "transcript_files": [str(text)] if has_text else []}]), encoding="utf-8")
    resolve = Path.resolve
    def unavailable(path, *args, **kwargs):
        if path == tmp_path:
            raise PermissionError("temporarily unable to resolve custom root")
        return resolve(path, *args, **kwargs)
    with monkeypatch.context() as rejected:
        if failure == "resolution":
            rejected.setattr(Path, "resolve", unavailable)
        else:
            rejected.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "1")
        server.cleanup_monitors_on_startup()
        server._save_monitors()
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert any(row.get("output_dir") == str(tmp_path) and row.get("audio_dir") == str(audio) for row in saved)
    assert (audio / "chunk_0000.wav").exists()
    monitor_registry.pending_audio_cleanup.clear()
    monitor_registry.completed_transcript_files.clear()
    server.cleanup_monitors_on_startup()
    assert not audio.exists() and not monitor_registry.pending_audio_cleanup
    assert bool(server.get_transcript_file("test")) is has_text


@pytest.mark.parametrize("recovery", ["startup", "retention"])
def test_interrupted_csv_exports_are_recovered_without_removing_saved_files(session, tmp_path, recovery):
    _, audio, log = session
    text = audio.parent / "transcript.txt"
    text.write_text("saved text", encoding="utf-8")
    destination = server.export_monitor_logs("test")
    previous = destination.read_bytes()
    unknown = destination.parent / ".unrelated-abcdefgh.tmp"
    unknown.write_text("keep", encoding="utf-8")
    child = r'''
import os, sys
from functools import partial
from pathlib import Path
root = Path(sys.argv[1])
os.environ['DOUYIN_GET_RUNTIME_ROOT'] = str(root/'runtime')
from dy_live import server
from dy_live import monitor_registry
monitor_registry.logs_dir = root
monitor_registry.finalized_states['test'] = {'id':'test','live_id':'123',
    'log_path':str(root/'live_123_test.jsonl')}
# Persist fixture rows before the forced exit, independent of Python's buffer size.
server.tempfile.NamedTemporaryFile = partial(server.tempfile.NamedTemporaryFile, buffering=1)
def interrupted(*args, **kwargs):
    for index in range(100):
        yield {'message_action':'语音','message_content':'speech '*150,
               'start_offset':index,'duration':1,'timestamp':'2026-10-06T10:00:00'}
    os._exit(23)
server.iter_persisted_monitor_logs = interrupted
server.export_monitor_logs('test')
'''
    for _ in range(2):
        result = subprocess.run([sys.executable, "-c", child, str(tmp_path)],
                                capture_output=True, text=True, timeout=15)
        assert result.returncode == 23, result.stderr
    leftovers = [path for path in destination.parent.glob(".*.tmp") if path != unknown]
    assert len(leftovers) == 2 and all(path.stat().st_size > 100000 for path in leftovers)
    if recovery == "startup":
        server.cleanup_monitors_on_startup()
    else:
        for path in leftovers:
            old = time.time() - 60 * 86400
            os.utime(path, (old, old))
        assert server.cleanup_expired_logs(retention_days=1) == 2
    assert set(destination.parent.glob(".*.tmp")) == {unknown}
    assert destination.read_bytes() == previous and log.exists()
    assert text.read_text(encoding="utf-8") == "saved text"
    assert unknown.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("monitor_id", ["test", "legacy-session"])
def test_csv_recovery_protects_active_export_and_retries_busy_file(monkeypatch, session, tmp_path, monitor_id):
    monitor_registry.monitors[monitor_id] = monitor_registry.monitors.pop("test")
    entered, release = threading.Event(), threading.Event()
    original_iter = server.iter_persisted_monitor_logs
    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        yield from original_iter(*args, **kwargs)
    monkeypatch.setattr(server, "iter_persisted_monitor_logs", blocked)
    outcomes, failures = [], []
    def export():
        try:
            outcomes.append(server.export_monitor_logs(monitor_id))
        except Exception as exc:
            failures.append(exc)
    worker = threading.Thread(target=export)
    worker.start()
    try:
        assert entered.wait(3)
        temporary = next((tmp_path / "exports").glob(".*.tmp"))
        server.cleanup_monitors_on_startup()
        assert server.cleanup_expired_logs(retention_days=1) == 0
        assert temporary.exists()
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive() and not failures and outcomes[0].is_file()
    orphan = temporary.with_name(".123_20261006_other-abcdefgh.tmp")
    orphan.write_text("abandoned export", encoding="utf-8")
    unlink = Path.unlink
    def busy(path, *args, **kwargs):
        if path == orphan:
            raise PermissionError("temporarily busy")
        return unlink(path, *args, **kwargs)
    with monkeypatch.context() as failed_cleanup:
        failed_cleanup.setattr(Path, "unlink", busy)
        server.cleanup_monitors_on_startup()
    assert orphan.exists()
    server.cleanup_monitors_on_startup()
    assert not orphan.exists() and outcomes[0].is_file()


def test_csv_recovery_preserves_links_and_directories(monkeypatch, session, tmp_path):
    _, _, _ = session
    exports = tmp_path / "exports"
    exports.mkdir()
    orphan = exports / ".123_20261006_test-abcdefgh.tmp"
    orphan.write_text("abandoned export", encoding="utf-8")
    directory = exports / ".123_20261006_other-abcdefgh.tmp"
    directory.mkdir()
    is_link = server.is_link_or_reparse
    for linked in (tmp_path, exports, orphan):
        with monkeypatch.context() as protected:
            protected.setattr(server, "is_link_or_reparse", lambda path, target=linked: path == target or is_link(path))
            server.cleanup_monitors_on_startup()
            assert orphan.exists() and directory.is_dir()
    server.cleanup_monitors_on_startup()
    assert not orphan.exists() and directory.is_dir()

"""Release review regressions: auth before parsing, bounded errors, durable shutdown."""

import io
import json
import queue
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient

from dy_live import audio_capture, server
from dy_live import monitor_registry
from dy_live import monitor_lifecycle
from services.asr.base import ChunkInfo, TranscriptSegment
from services.asr.cloud_asr import CloudASREngine
from services.asr.config import ASRConfig
from services.asr.pipeline import TranscriptionPipeline
from services.asr.pcm_chunk import build_wav
from services.transcribe.models import CloudProviderError


def live(audio):
    instance = server.DouyinLive("123", SimpleNamespace(cookie_str=""),
                                enable_transcribe=True, asr_engine="cloud", monitor_id="test")
    instance._audio_dir = str(audio)
    instance._asr_mode = "cloud"
    instance._transcribe_status = "transcribing"
    instance._log = Mock()
    return instance


def chunk(path, index=0):
    return ChunkInfo(index, str(path), 1000 + index, index, 1)


def isolate(monkeypatch, item, log, root):
    monkeypatch.setattr(monitor_registry, "monitors", {"test": {"live_obj": item, "log_path": log,
        "log_buffer": [], "live_id": "123", "room_url": "https://live.douyin.com/123"}})
    monkeypatch.setattr(monitor_registry, "draining", {})
    monkeypatch.setattr(monitor_registry, "finalizing_jobs", {})
    monkeypatch.setattr(monitor_registry, "finalized_states", {})
    monkeypatch.setattr(monitor_registry, "completed_transcript_files", {})
    monkeypatch.setattr(monitor_registry, "pending_audio_cleanup", {})
    monkeypatch.setattr(monitor_registry, "state_path", root / "state.json")
    monkeypatch.setattr(monitor_registry, "logs_dir", root)


@pytest.mark.parametrize("header,status", [(None, 401), ("Bearer wrong-token", 403), ("Basic token", 401)])
def test_upload_auth_rejects_before_multipart(monkeypatch, header, status):
    import web_server
    from starlette.formparsers import MultiPartParser

    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "test-upload-access-token")
    parse = Mock(side_effect=AssertionError("Unauthorized body must not be parsed"))
    monkeypatch.setattr(MultiPartParser, "parse", parse)
    response = TestClient(web_server.app).post("/api/transcribe/upload-draft",
        files={"file": ("audio.wav", b"0" * (2 * 1024 * 1024), "audio/wav")},
        headers={"Authorization": header} if header else {})
    assert response.status_code == status
    assert response.headers["connection"] == "close"
    parse.assert_not_called()


def test_upload_valid_key_still_saves_and_disabled_upload_does_not_parse(monkeypatch):
    import web_server
    from starlette.formparsers import MultiPartParser

    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "test-upload-access-token")
    client = TestClient(web_server.app)
    response = client.post("/api/transcribe/upload-draft",
        files={"file": ("audio.wav", b"audio", "audio/wav")},
        headers={"Authorization": "Bearer test-upload-access-token"})
    assert response.status_code == 200
    path = Path(response.json()["data"]["path"])
    try:
        assert path.read_bytes() == b"audio"
    finally:
        path.unlink()
    monkeypatch.setenv("DOUYIN_GET_DISABLE_MEDIA_UPLOAD", "1")
    parse = Mock(side_effect=AssertionError("Disabled uploads must not be parsed"))
    monkeypatch.setattr(MultiPartParser, "parse", parse)
    response = client.post("/api/transcribe/upload-draft", files={"file": ("audio.wav", b"audio")})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "upload_disabled"
    parse.assert_not_called()
    client.close()


@pytest.mark.parametrize("code", ["authentication_failed", "rate_limited", "network_error"])
def test_cloud_failure_is_visible_in_live_api_and_not_success(monkeypatch, tmp_path, code):
    audio = tmp_path / "audio"
    audio.mkdir()
    path = audio / "chunk_0000.wav"
    path.write_bytes(b"audio")
    item = live(audio)
    log = tmp_path / "live_123_test.jsonl"
    isolate(monkeypatch, item, log, tmp_path)
    engine = CloudASREngine(ASRConfig())
    engine._provider = SimpleNamespace(transcribe_chunk=Mock(side_effect=CloudProviderError("识别失败", code=code)))
    item._chunk_queue.put(chunk(path))
    item._pipeline = TranscriptionPipeline(item._chunk_queue, engine, Mock(), 1000, ASRConfig(),
        release_chunk=item._release_audio_chunk, on_event=item._on_pipeline_event)
    item._pipeline.stop()
    item._pipeline.start()
    item._pipeline.join(3)
    result = server.get_transcript("test")
    assert result["status"] == "error"
    assert result["diag"]["error_code"] == code
    assert result["diag"]["last_error"] == "识别失败"
    assert result["diag"]["failed_chunks"] == 1
    assert result["diag"]["successful_chunks"] == result["chunk_count"] == 0
    assert result["diag"]["incomplete"]
    assert not path.exists()


def test_silence_recovery_and_failure_have_distinct_counts(tmp_path):
    item = live(tmp_path)
    recognize = Mock(side_effect=[CloudProviderError("network", code="network_error"), [],
                                  [TranscriptSegment(0, 1, "恢复后的语音")]])
    records = []
    for index in range(3):
        item._chunk_queue.put(chunk("unused.wav", index))
    item._pipeline = TranscriptionPipeline(item._chunk_queue, SimpleNamespace(name="cloud", transcribe_chunk=recognize),
        records.append, 1000, ASRConfig(), on_event=item._on_pipeline_event)
    item._pipeline.stop()
    item._pipeline.start()
    item._pipeline.join(3)
    stats = item._asr_snapshot()
    assert stats["failed_chunks"] == stats["silent_chunks"] == stats["successful_chunks"] == 1
    assert stats["processed_chunks"] == 2
    assert stats["incomplete"] and not stats["last_error"]
    assert item._transcribe_status == "transcribing"
    assert records[0]["message_content"] == "恢复后的语音"


@pytest.mark.parametrize("provider_name", ["qwen", "mimo"])
def test_provider_empty_response_is_valid_and_missing_payload_is_failure(monkeypatch, tmp_path, provider_name):
    from services.asr.providers.mimo_asr import MimoLiveProvider
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider
    provider = (QwenLiveProvider if provider_name == "qwen" else MimoLiveProvider)(api_key="test-key")
    path = tmp_path / "chunk.wav"
    path.write_bytes(build_wav(b"\x01\x00" * 16000))
    payload = ({"output": {"choices": [{"message": {"content": [{"text": ""}]}}]}}
               if provider_name == "qwen" else {"choices": [{"message": {"content": ""}}]})
    response = Mock(status_code=200)
    response.json.return_value = payload
    monkeypatch.setattr(requests, "post", Mock(return_value=response))
    assert provider.transcribe_chunk(chunk(path)) == []
    response.json.return_value = {}
    with pytest.raises(CloudProviderError):
        provider.transcribe_chunk(chunk(path))


@pytest.mark.parametrize("provider_name", ["qwen", "mimo"])
def test_live_retry_budget_limits_wait_and_preserves_file_until_terminal(monkeypatch, tmp_path, provider_name):
    from services.asr.providers.mimo_asr import MimoLiveProvider
    from services.asr.providers.qwen_audio_flash import QwenLiveProvider
    provider = (QwenLiveProvider if provider_name == "qwen" else MimoLiveProvider)(api_key="test-key")
    provider.live_request_budget = 0.05
    path = tmp_path / "chunk.wav"
    path.write_bytes(build_wav(b"\x01\x00" * 16000))
    def post(*args, **kwargs):
        assert path.exists()
        # connect = remaining/3, read = remaining - connect; the float round-trip
        # can exceed the budget by 1 ulp, which is irrelevant to the HTTP layer.
        assert sum(kwargs["timeout"]) <= provider.live_request_budget + 1e-6
        raise requests.Timeout("timeout")
    mocked = Mock(side_effect=post)
    monkeypatch.setattr(requests, "post", mocked)
    started = time.monotonic()
    with pytest.raises(CloudProviderError) as error:
        provider.transcribe_chunk(chunk(path))
    assert error.value.code == "request_timeout"
    assert time.monotonic() - started < 0.5
    assert mocked.call_count == 1
    assert path.exists()


@pytest.mark.parametrize("manual", [False, True])
def test_capture_flushes_partial_buffer_and_reader_queue(monkeypatch, tmp_path, manual):
    stop = threading.Event()
    real_queue = queue.Queue
    class DeliveredQueue(real_queue):
        def get(self, *args, **kwargs):
            value = super().get(*args, **kwargs)
            if manual and value is not None:
                stop.set()
            return value
    proc = SimpleNamespace(stdout=Mock(read=Mock(side_effect=[b"\0" * 32000, b"\0" * 16000, b""])),
                           stderr=io.BytesIO(), poll=Mock(return_value=0), wait=Mock(return_value=0))
    chunks = real_queue()
    capturer = audio_capture.AudioCapturer("https://example.invalid/live", str(tmp_path), chunks,
                                          write_full_audio=False)
    monkeypatch.setattr(audio_capture.subprocess, "Popen", Mock(return_value=proc))
    monkeypatch.setattr(audio_capture.queue, "Queue", DeliveredQueue)
    monkeypatch.setattr(capturer, "_get_ffmpeg_path", lambda: "mock-ffmpeg")
    capturer.run(stop)
    saved = chunks.get_nowait()
    assert saved.duration == 1.5 and chunks.empty()
    import wave
    with wave.open(saved.path) as wav:
        assert wav.getnframes() == 24000
    assert not (tmp_path / "full_audio.pcm").exists()


def test_final_transcripts_filter_system_noise_and_invalid_offsets_across_rotations(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor_registry, "completed_transcript_files", {})
    audio = tmp_path / "session" / "audio"
    audio.mkdir(parents=True)
    item = live(audio)
    log = tmp_path / "live_123_test.jsonl"
    archive = Path(str(log) + ".20261006_100000")
    records = [{"message_action": "语音", "message_content": "系统就绪"},
               {"message_action": "语音", "message_content": "错误偏移", "start_offset": -1},
               {"message_action": "语音", "message_content": "第一句", "start_offset": 0, "duration": 1},
               {"message_action": "语音", "message_content": "[噪音/静音已过滤]", "start_offset": 1},
               {"message_action": "语音", "message_content": "第二句", "start_offset": 2, "duration": 1}]
    archive.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records[:3]), encoding="utf-8")
    log.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records[3:]), encoding="utf-8")
    item._write_live_transcripts("test-filter", log, "cloud", "realtime")
    for fmt in ("txt", "md", "srt"):
        text = (audio.parent / f"transcript.{fmt}").read_text(encoding="utf-8")
        assert text.index("第一句") < text.index("第二句")
        assert "系统就绪" not in text and "错误偏移" not in text and "静音已过滤" not in text


@pytest.mark.parametrize("failed", [False, True])
def test_late_cloud_result_after_initial_drain_is_published_or_reported(monkeypatch, tmp_path, failed):
    audio = tmp_path / "123_test" / "audio"
    audio.mkdir(parents=True)
    path = audio / "chunk_0000.wav"
    path.write_bytes(b"audio")
    item = live(audio)
    item.stop = Mock()
    log = tmp_path / "live_123_test.jsonl"
    log.write_text(json.dumps({"message_action": "语音", "message_content": "已有语音",
                               "start_offset": 0, "duration": 1}, ensure_ascii=False) + "\n", encoding="utf-8")
    isolate(monkeypatch, item, log, tmp_path)
    entered, release = threading.Event(), threading.Event()
    def recognize(_):
        entered.set()
        assert release.wait(5)
        if failed:
            raise CloudProviderError("late failure", code="network_error")
        return [TranscriptSegment(0, 1, "晚到成功结果")]
    item._chunk_queue.put(chunk(path, 1))
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=recognize),
        lambda record: server._store_monitor_record("test", log, [], record), 1000, ASRConfig(),
        release_chunk=item._release_audio_chunk, on_event=item._on_pipeline_event)
    drain = item._drain_transcription
    item._drain_transcription = lambda: drain(audio_timeout=0, pipeline_timeout=0.01)
    item._pipeline.start()
    try:
        assert entered.wait(3)
        server._finalize_monitor("test", "removed")
        item._final_thread.join(3)
        assert item._transcribe_status == "error" and path.exists()
        assert "已有语音" in (audio.parent / "transcript.txt").read_text(encoding="utf-8")
        assert not server._store_monitor_record("test", log, [], {"message_action": "系统", "message_content": "late"})
        release.set()
        item._pipeline.join(3)
        item._cleanup_thread.join(3)
        text = (audio.parent / "transcript.txt").read_text(encoding="utf-8")
        assert ("晚到成功结果" in text) is not failed
        assert item._transcribe_status == ("error" if failed else "done")
        assert not path.exists() and "test" not in monitor_registry.draining
        assert server.get_transcript_file("test", "txt") == str(audio.parent / "transcript.txt")
        assert monitor_registry.finalized_states["test"]["asr_diag"]["failed_chunks"] == int(failed)
    finally:
        release.set()
        item._pipeline.stop()
        item._pipeline.join(3)
        if item._cleanup_thread is not None:
            item._cleanup_thread.join(3)
        server._close_log_handle(log)


def test_startup_cleans_only_marked_inactive_cloud_audio_and_preserves_text(monkeypatch, tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    cloud = output / "123_dead" / "audio"
    cloud.mkdir(parents=True)
    audio_capture.mark_cloud_audio(cloud, "dead")
    (cloud / "chunk_0000.wav").write_bytes(b"audio")
    text = cloud.parent / "transcript.txt"
    text.write_text("文字保留", encoding="utf-8")
    local = output / "124_local" / "audio"
    local.mkdir(parents=True)
    (local / "full_audio.pcm").write_bytes(b"local recording")
    active = output / "125_active" / "audio"
    active.mkdir(parents=True)
    audio_capture.mark_cloud_audio(active, "active")
    (active / "chunk_0000.wav").write_bytes(b"active reading")
    item = live(active)
    isolate(monkeypatch, item, tmp_path / "unused.jsonl", tmp_path)
    state = monitor_registry.state_path
    state.write_text(json.dumps([{"id": "dead", "output_dir": str(output), "transcript_files": [str(text)]}]), encoding="utf-8")
    assert server.cleanup_monitors_on_startup() == 1
    assert not cloud.exists()
    assert text.read_text(encoding="utf-8") == "文字保留"
    assert (local / "full_audio.pcm").exists() and (active / "chunk_0000.wav").exists()
    assert server.get_transcript_file("dead", "txt") == str(text)
    monitor_registry.monitors.clear()
    server._save_monitors()
    monitor_registry.completed_transcript_files.clear()
    server.cleanup_monitors_on_startup()
    assert server.get_transcript_file("dead", "txt") == str(text)


def test_shutdown_waits_for_final_transcripts_and_audio_cleanup(monkeypatch, tmp_path):
    audio = tmp_path / "123_test" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "test")
    (audio / "chunk_0000.wav").write_bytes(b"audio")
    item = live(audio)
    item.stop = Mock()
    log = tmp_path / "live_123_test.jsonl"
    log.write_text(json.dumps({"message_action": "语音", "message_content": "退出前文字",
                               "start_offset": 0, "duration": 1}, ensure_ascii=False) + "\n", encoding="utf-8")
    isolate(monkeypatch, item, log, tmp_path)
    server.shutdown_monitors(timeout=3)
    assert not audio.exists()
    assert "退出前文字" in (audio.parent / "transcript.txt").read_text(encoding="utf-8")
    assert not monitor_registry.monitors and monitor_registry.finalized_states["test"]["asr_diag"]["audio_cleaned"]


def test_three_failures_stop_recognition_and_count_remaining_gaps(tmp_path):
    item = live(tmp_path)
    recognize = Mock(side_effect=CloudProviderError("网络错误", code="network_error"))
    released = []
    for index in range(5):
        item._chunk_queue.put(chunk("unused.wav", index))
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=recognize), Mock(), 1000, ASRConfig(),
        release_chunk=lambda c: released.append(c.index), on_event=item._on_pipeline_event)
    item._pipeline.stop()
    item._pipeline.start()
    item._pipeline.join(3)
    diag = item._asr_snapshot()
    assert recognize.call_count == 3 and released == list(range(5))
    assert diag["failed_chunks"] == 3 and diag["abandoned_chunks"] == 2
    assert diag["fatal_error"] and item._audio_stop_event.is_set()
    assert diag["error_code"] == "network_error" and diag["last_error"] == "网络错误"
    assert len(diag["missing_ranges"]) == 5 and diag["processed_chunks"] == 0


def test_overload_records_dropped_ranges_instead_of_reporting_full_success(tmp_path):
    item = live(tmp_path)
    recognized = []
    def recognize(c):
        recognized.append(c.index)
        item._pipeline.stop()
        return [TranscriptSegment(0, 1, "最新语音")]
    for index in range(6):
        item._chunk_queue.put(chunk("unused.wav", index))
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=recognize), Mock(), 1000, ASRConfig(),
        on_event=item._on_pipeline_event)
    item._pipeline.start()
    item._pipeline.join(3)
    diag = item._asr_snapshot()
    assert recognized == [5] and diag["successful_chunks"] == 1
    assert diag["dropped_chunks"] == 5 and diag["queued_chunks"] == 0
    assert diag["incomplete"] and [r["index"] for r in diag["missing_ranges"]] == list(range(5))


def test_shutdown_budget_abandons_queued_audio_without_new_requests(tmp_path):
    item = live(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def recognize(c):
        entered.set()
        assert release.wait(3)
        return [TranscriptSegment(0, 1, "已完成请求")]
    recognize_mock = Mock(side_effect=recognize)
    item._chunk_queue.put(chunk("unused.wav", 0))
    item._chunk_queue.put(chunk("unused.wav", 1))
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=recognize_mock), Mock(), 1000, ASRConfig(),
        on_event=item._on_pipeline_event)
    item._pipeline.start()
    try:
        assert entered.wait(3)
        item._pipeline.stop(max_seconds=0)
        release.set()
        item._pipeline.join(3)
        diag = item._asr_snapshot()
        assert recognize_mock.call_count == 1
        assert diag["successful_chunks"] == diag["abandoned_chunks"] == 1
        assert diag["incomplete"] and diag["queued_chunks"] == 0
    finally:
        release.set()
        item._pipeline.stop()
        item._pipeline.join(3)


@pytest.mark.parametrize("state_payload", [None, "invalid json"])
def test_startup_without_valid_index_still_recovers_marked_default_audio(monkeypatch, tmp_path, state_payload):
    audio = tmp_path / "output" / "123_dead" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "dead")
    (audio / "chunk_0000.wav").write_bytes(b"orphan")
    state = tmp_path / "state.json"
    if state_payload is not None:
        state.write_text(state_payload, encoding="utf-8")
    monkeypatch.setattr(monitor_registry, "state_path", state)
    monkeypatch.setattr(server, "_resolve_record_dir", lambda value=None: str(tmp_path / "output"))
    monkeypatch.setattr(monitor_registry, "monitors", {})
    monkeypatch.setattr(monitor_registry, "draining", {})
    assert server.cleanup_monitors_on_startup() == 0
    assert not audio.exists()
    assert state.exists()
    if state_payload is None:
        assert json.loads(state.read_text(encoding="utf-8")) == []
    else:
        assert state.read_text(encoding="utf-8") == state_payload


def test_cleanup_rejects_mismatched_owner_and_preserves_unknown_files(tmp_path):
    audio = tmp_path / "123_dead" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "dead")
    chunk_file = audio / "chunk_0000.wav"
    chunk_file.write_bytes(b"audio")
    keep = audio / "unrelated.txt"
    keep.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="不匹配"):
        audio_capture.cleanup_marked_cloud_audio(audio, "other")
    assert chunk_file.exists()
    assert audio_capture.cleanup_marked_cloud_audio(audio, "dead") == 1
    assert keep.read_text(encoding="utf-8") == "keep"


def test_failed_text_write_is_reported_before_audio_release(monkeypatch, tmp_path):
    item = live(tmp_path)
    log = tmp_path / "live_123_test.jsonl"
    isolate(monkeypatch, item, log, tmp_path)
    monkeypatch.setattr(server, "_append_log_record", Mock(side_effect=OSError("disk full")))
    released = []
    item._chunk_queue.put(chunk("unused.wav"))
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=lambda _: [TranscriptSegment(0, 1, "语音文字")]),
        lambda r: server._store_monitor_record("test", log, [], r), 1000, ASRConfig(),
        release_chunk=lambda _: released.append(item._asr_snapshot()["failed_chunks"]),
        on_event=item._on_pipeline_event)
    item._pipeline.stop()
    item._pipeline.start()
    item._pipeline.join(3)
    assert released == [1] and item._asr_snapshot()["successful_chunks"] == 0
    assert item._asr_snapshot()["last_error"] == "识别文字未能保存"


def test_unclean_child_exit_is_recovered_by_a_new_process(tmp_path):
    runtime = tmp_path / "runtime"
    environment = {**os.environ, "DOUYIN_GET_RUNTIME_ROOT": str(runtime),
                   "DOUYIN_GET_DISABLE_HISTORY_AUDIT": "1"}
    source = """
import json, os
from pathlib import Path
from dy_live import server, audio_capture
from dy_live import monitor_registry
output = Path(server._resolve_record_dir())
audio = output / '123_dead' / 'audio'
audio.mkdir(parents=True)
audio_capture.mark_cloud_audio(audio, 'dead')
(audio / 'chunk_0000.wav').write_bytes(b'crash audio')
text = audio.parent / 'transcript.txt'
text.write_text('saved text', encoding='utf-8')
monitor_registry.state_path.parent.mkdir(parents=True, exist_ok=True)
monitor_registry.state_path.write_text(json.dumps([
    {'id': 'dead', 'status': 'running', 'output_dir': str(output), 'transcript_files': [str(text)]}
]), encoding='utf-8')
os._exit(23)
"""
    crashed = subprocess.run([sys.executable, "-c", source], env=environment, capture_output=True, timeout=15)
    assert crashed.returncode == 23
    output = runtime / "datas" / "Downloads" / "live"
    assert (output / "123_dead" / "audio" / "chunk_0000.wav").is_file()
    restarted_then_crashed = subprocess.run([sys.executable, "-c", """
import os
from dy_live import server
server.cleanup_monitors_on_startup()
os._exit(24)
"""], env=environment, capture_output=True, timeout=15)
    assert restarted_then_crashed.returncode == 24
    saved_index = json.loads((runtime / "datas" / "monitor_states.json").read_text(encoding="utf-8"))
    assert saved_index[0]["id"] == "dead" and saved_index[0]["status"] == "completed"
    recovered = subprocess.run([sys.executable, "-c", """
import json
from pathlib import Path
from dy_live import server
count = server.cleanup_monitors_on_startup()
audio = Path(server._resolve_record_dir()) / '123_dead' / 'audio'
text = server.get_transcript_file('dead', 'txt')
print(json.dumps({'count': count, 'audio_exists': audio.exists(),
                  'text': Path(text).read_text(encoding='utf-8') if text else ''}))
"""], env=environment, capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert recovered.returncode == 0, recovered.stderr
    assert json.loads(recovered.stdout.splitlines()[-1]) == {
        "count": 1, "audio_exists": False, "text": "saved text"}


def test_default_live_output_is_isolated_per_runtime_root(monkeypatch, tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    # 录制目录解析已迁至 dy_live.inputs，隔离点随之移动
    monkeypatch.setattr("dy_live.inputs.get_runtime_root", lambda: first)
    assert Path(server._resolve_record_dir()) == first / "datas" / "Downloads" / "live"
    monkeypatch.setattr("dy_live.inputs.get_runtime_root", lambda: second)
    assert Path(server._resolve_record_dir()) == second / "datas" / "Downloads" / "live"


@pytest.mark.parametrize("expired", [False, True])
def test_late_producer_tail_is_recognized_or_counted_before_cleanup(monkeypatch, tmp_path, expired):
    audio = tmp_path / "123_test" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "test")
    item = live(audio)
    item.stop = Mock()
    log = tmp_path / "live_123_test.jsonl"
    log.write_text(json.dumps({"message_action": "语音", "message_content": "已有文字",
        "start_offset": 0, "duration": 1}, ensure_ascii=False) + "\n", encoding="utf-8")
    isolate(monkeypatch, item, log, tmp_path)
    monkeypatch.setattr(ASRConfig, "from_env", lambda: ASRConfig(cloud_shutdown_budget=0 if expired else 90))
    release = threading.Event()
    path = audio / "chunk_0001.wav"
    def produce():
        assert release.wait(3)
        path.write_bytes(b"tail audio")
        item._chunk_queue.put(chunk(path, 1))
    def recognize(c):
        assert Path(c.path).read_bytes() == b"tail audio"
        return [TranscriptSegment(0, 1, "末尾语音")]
    recognize_mock = Mock(side_effect=recognize)
    item._audio_thread = threading.Thread(target=produce)
    item._pipeline = TranscriptionPipeline(item._chunk_queue,
        SimpleNamespace(name="cloud", transcribe_chunk=recognize_mock),
        lambda r: server._store_monitor_record("test", log, [], r), 1000, ASRConfig(),
        release_chunk=item._release_audio_chunk, on_event=item._on_pipeline_event)
    drain = item._drain_transcription
    item._drain_transcription = lambda: drain(audio_timeout=0.01, pipeline_timeout=0.01)
    item._audio_thread.start()
    item._pipeline.start()
    try:
        server._finalize_monitor("test", "removed")
        item._final_thread.join(3)
        assert item._pipeline.is_alive() and item._transcribe_status == "error"
        assert "已有文字" in (audio.parent / "transcript.txt").read_text(encoding="utf-8")
        release.set()
        item._audio_thread.join(3)
        item._pipeline.join(3)
        item._cleanup_thread.join(3)
        diag = item._asr_snapshot()
        assert item._chunk_queue.empty() and diag["drained"]
        assert diag["abandoned_chunks"] == int(expired)
        assert diag["successful_chunks"] == int(not expired)
        assert recognize_mock.call_count == int(not expired)
        assert item._transcribe_status == ("error" if expired else "done")
        for fmt in ("txt", "md", "srt"):
            text = (audio.parent / f"transcript.{fmt}").read_text(encoding="utf-8")
            assert "已有文字" in text
            assert ("末尾语音" in text) is not expired
        if expired:
            assert diag["incomplete"] and diag["missing_ranges"][0]["index"] == 1
        assert not audio.exists() and not monitor_registry.finalizing_jobs
    finally:
        release.set()
        item._audio_thread.join(3)
        item._pipeline.stop()
        item._pipeline.join(3)
        if item._cleanup_thread is not None:
            item._cleanup_thread.join(3)
        server._close_log_handle(log)


@pytest.mark.parametrize("real_pipeline", [False, True])
def test_dead_pipeline_leftovers_are_counted_as_abandoned(monkeypatch, tmp_path, real_pipeline):
    audio = tmp_path / "123_test" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "test")
    item = live(audio)
    log = tmp_path / "live_123_test.jsonl"
    log.write_text("", encoding="utf-8")
    isolate(monkeypatch, item, log, tmp_path)
    if real_pipeline:
        item._pipeline = TranscriptionPipeline(item._chunk_queue, Mock(), Mock(), 1000, ASRConfig(),
            release_chunk=item._release_audio_chunk, on_event=item._on_pipeline_event)
        item._pipeline.stop()
        item._pipeline.start()
        item._pipeline.join(3)
    path = audio / "chunk_0000.wav"
    path.write_bytes(b"unconsumed")
    item._chunk_queue.put(chunk(path))
    item._asr_diag["drained"] = False
    item._cleanup_cloud_audio("test", log)
    diag = item._asr_snapshot()
    assert diag["abandoned_chunks"] == 1 and diag["incomplete"]
    assert item._transcribe_status == "error" and item._chunk_queue.empty()
    assert not audio.exists()
    assert "本场转写不完整" in (audio.parent / "transcript.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("phase", ["final", "cleanup"])
def test_shutdown_waits_for_removed_room_until_all_exports_finish(monkeypatch, tmp_path, phase):
    audio = tmp_path / "123_test" / "audio"
    audio.mkdir(parents=True)
    audio_capture.mark_cloud_audio(audio, "test")
    item = live(audio)
    item.stop = Mock()
    log = tmp_path / "live_123_test.jsonl"
    log.write_text(json.dumps({"message_action": "语音", "message_content": "保留文字",
        "start_offset": 0, "duration": 1}, ensure_ascii=False) + "\n", encoding="utf-8")
    isolate(monkeypatch, item, log, tmp_path)
    entered, release, recognition_started, recognition_release = [threading.Event() for _ in range(4)]
    original = item._write_live_transcripts
    def slow_write(mid, path, engine, mode):
        if mode == "realtime":
            entered.set()
            assert release.wait(5)
        original(mid, path, engine, mode)
    item._write_live_transcripts = slow_write
    if phase == "cleanup":
        path = audio / "chunk_0000.wav"
        path.write_bytes(b"audio")
        def recognize(_):
            recognition_started.set()
            assert recognition_release.wait(5)
            return [TranscriptSegment(0, 1, "晚到文字")]
        item._chunk_queue.put(chunk(path, 1))
        item._pipeline = TranscriptionPipeline(item._chunk_queue,
            SimpleNamespace(name="cloud", transcribe_chunk=recognize),
            lambda r: server._store_monitor_record("test", log, [], r), 1000, ASRConfig(),
            release_chunk=item._release_audio_chunk, on_event=item._on_pipeline_event)
        drain = item._drain_transcription
        item._drain_transcription = lambda: drain(audio_timeout=0, pipeline_timeout=0.01)
        item._pipeline.start()
        assert recognition_started.wait(3)
    shutdown_done = threading.Event()
    def shutdown():
        server.shutdown_monitors(timeout=3)
        shutdown_done.set()
    shutdown_thread = threading.Thread(target=shutdown)
    try:
        server._finalize_monitor("test", "removed")
        if phase == "cleanup":
            item._final_thread.join(3)
            recognition_release.set()
            item._pipeline.join(3)
        assert entered.wait(3)
        assert not monitor_registry.monitors and not monitor_registry.draining
        assert monitor_registry.finalizing_jobs
        assert server.cleanup_orphan_cloud_audio([{"output_dir": str(tmp_path)}]) == 0
        assert audio.exists()
        shutdown_thread.start()
        assert not shutdown_done.wait(0.1)
        release.set()
        shutdown_thread.join(3)
        assert shutdown_done.is_set() and not shutdown_thread.is_alive()
        assert not item._final_thread.is_alive()
        assert item._cleanup_thread is None or not item._cleanup_thread.is_alive()
        assert not audio.exists() and not monitor_registry.finalizing_jobs
        assert "保留文字" in Path(server.get_transcript_file("test", "txt")).read_text(encoding="utf-8")
    finally:
        release.set()
        recognition_release.set()
        if shutdown_thread.ident is not None:
            shutdown_thread.join(3)
        if item._pipeline is not None:
            item._pipeline.stop()
            item._pipeline.join(3)
        if item._final_thread is not None:
            item._final_thread.join(3)
        if item._cleanup_thread is not None:
            item._cleanup_thread.join(3)
        server._close_log_handle(log)


def test_startup_failed_index_replace_preserves_previous_recovery_data(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor_lifecycle, "_monitors_save_failures", 0)
    monkeypatch.setattr(monitor_lifecycle, "_monitors_save_failed", False)
    isolate(monkeypatch, live(tmp_path / "audio"), tmp_path / "live_123_test.jsonl", tmp_path)
    monitor_registry.monitors.clear()
    text = tmp_path / "transcript.txt"
    text.write_text("保留文字", encoding="utf-8")
    state = monitor_registry.state_path
    original = json.dumps([{"id": "test", "status": "running", "transcript_files": [str(text)]}])
    state.write_text(original, encoding="utf-8")
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("disk unavailable")))
    assert server.cleanup_monitors_on_startup() == 1
    assert state.read_text(encoding="utf-8") == original
    monitor_registry.completed_transcript_files.clear()
    assert server.cleanup_monitors_on_startup() == 1
    assert server.get_transcript_file("test") == str(text)

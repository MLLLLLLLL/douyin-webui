"""Production reproductions: MiMo hallucinates on digital silence; offline is terminal."""

from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from dy_live import server
from services.asr.base import ChunkInfo
from services.asr.pcm_chunk import build_wav
from services.asr.providers.mimo_asr import MimoLiveProvider


def test_digital_silence_does_not_become_zero_caption(tmp_path, monkeypatch):
    path = tmp_path / "silent.wav"
    path.write_bytes(build_wav(bytes(640000)))
    provider = MimoLiveProvider(api_key="test-key")
    request = Mock(return_value="0.")  # Observed production response to 20s silence.
    monkeypatch.setattr(provider, "_request_with_retry", request)
    assert provider.transcribe_chunk(ChunkInfo(0, str(path), 1000, 0, 20)) == []
    request.assert_not_called()


def test_quiet_nonzero_audio_keeps_numeric_speech(tmp_path, monkeypatch):
    path = tmp_path / "quiet.wav"
    path.write_bytes(build_wav(b"\x01\x00" * 16000))
    provider = MimoLiveProvider(api_key="test-key")
    monkeypatch.setattr(provider, "_request_with_retry", lambda *args, **kwargs: "0.")
    assert [s.text for s in provider.transcribe_chunk(ChunkInfo(0, str(path), 1000, 0, 1))] == ["0."]


def live_with_room(monkeypatch, room):
    class API:
        def __init__(self, cookie):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def fetch_live_info(self, live_id):
            return room() if callable(room) else room

    monkeypatch.setattr(server, "DouyinAPI", API)
    live = server.DouyinLive("123", SimpleNamespace(cookie_str=""), enable_transcribe=True, monitor_id="test")
    live._log = Mock()
    live._audio_stop_event.wait = lambda *_: False
    return live


def test_explicit_offline_ends_without_retry_even_with_stale_url(monkeypatch):
    live = live_with_room(monkeypatch, {"room_id": "456", "room_status": "4",
                                     "stream_urls": {"flv": {"HD1": "https://example.invalid/stale.flv"}}})
    live._asr_diag["stream_url_ok"] = True
    monkeypatch.setattr(server, "AudioCapturer", Mock(side_effect=AssertionError("Offline stream must not start")))
    live._audio_capture("test")
    assert live._transcribe_status == "idle"
    assert live._asr_diag["attempts"] == 1
    assert not live._asr_diag["stream_url_ok"]
    assert not live._asr_diag["last_error"]


def test_stream_expiry_followed_by_offline_clears_retry_error(monkeypatch):
    rooms = iter([{"room_id": "456", "room_status": "2", "stream_urls": {
        "flv": {"HD1": "https://example.invalid/live.flv"}}},
        {"room_id": "456", "room_status": "4", "stream_urls": {}}])
    live = live_with_room(monkeypatch, lambda: next(rooms))

    class Capturer:
        chunk_index = 0
        stream_elapsed = 0

        def __init__(self, **kwargs):
            pass

        def run(self, stop):
            raise server.StreamExpiredError("EOF with error")

    monkeypatch.setattr(server, "AudioCapturer", Capturer)
    live._audio_capture("test")
    assert live._transcribe_status == "idle"
    assert live._asr_diag["attempts"] == 2
    assert not live._asr_diag["last_error"]
    assert not live._asr_diag["last_error_at"]


def test_offline_preserves_recognition_failure(monkeypatch):
    live = live_with_room(monkeypatch, {"room_id": "456", "room_status": "4"})
    live._set_asr_error("识别超时")
    live._asr_diag.update(error_code="request_timeout", incomplete=True)
    live._audio_capture("test")
    assert live._asr_diag["last_error"] == "识别超时"
    assert live._asr_diag["error_code"] == "request_timeout"
    assert live._asr_diag["incomplete"]


def test_recognition_failure_during_offline_cleanup_keeps_its_reason(monkeypatch):
    live = live_with_room(monkeypatch, {"room_id": "456", "room_status": "4"})
    live._set_asr_error("刷新拉流地址", source="capture")
    checked, finished = threading.Event(), threading.Event()

    class InterleavedDiag(dict):
        armed = True

        def get(self, key, default=None):
            value = super().get(key, default)
            if key == "fatal_error" and self.armed:
                self.armed = False
                checked.set()
                # With synchronization the writer waits until cleanup releases
                # its lock; without it this forces the original lost update.
                finished.wait(0.2)
            return value

    live._asr_diag = InterleavedDiag(live._asr_diag)

    def fail():
        if checked.wait(2):
            live._on_pipeline_event({"stats": {}, "kind": "failed", "index": 0,
                "start_offset": 0, "duration": 20, "error": "识别请求超时",
                "code": "request_timeout", "fatal": False})
        finished.set()

    writer = threading.Thread(target=fail)
    writer.start()
    live._audio_capture("test")
    writer.join(2)
    assert not writer.is_alive()
    assert live._asr_diag["last_error"] == "识别请求超时"
    assert live._asr_diag["error_code"] == "request_timeout"
    assert live._transcribe_status == "error"


@pytest.mark.parametrize("room", [None, {"room_id": "456", "room_status": "2", "stream_urls": {}},
                                    {"room_status": "4", "stream_urls": {}}])
def test_unknown_or_live_missing_stream_still_reports_failure(monkeypatch, room):
    live = live_with_room(monkeypatch, room)
    live._asr_diag["stream_url_ok"] = True
    live._audio_capture("test")
    assert live._transcribe_status == "error"
    assert live._asr_diag["attempts"] == 5
    assert not live._asr_diag["stream_url_ok"]
    assert live._asr_diag["last_error"]

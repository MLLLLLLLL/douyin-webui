"""Audio timestamps follow PCM time; decoder errors remain visible failures."""

import io
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from dy_live import audio_capture
from services.asr.base import ChunkInfo, TranscriptSegment
from services.asr.config import ASRConfig
from services.asr.local_whisper import LocalWhisperEngine
from services.asr.pipeline import TranscriptionPipeline
from services.asr.providers.sherpa_onnx import SherpaOnnxEngine


def _capture(monkeypatch, root, *, start, duration, initial_index=0, elapsed=0, stop=False, startup_delay=0):
    clock = SimpleNamespace(now=start)
    stopped = threading.Event()

    class AudioPipe(io.BytesIO):
        def read(self, size=-1):
            # ffmpeg can deliver buffered PCM before the consumer writes any WAV.
            first_read = self.tell() == 0
            data = super().read(size)
            clock.now = (start + startup_delay + len(data) / 32000 if first_read
                         else start + startup_delay + duration + 30)
            if stop and not data:
                stopped.set()
            return data

    process = SimpleNamespace(
        stdout=AudioPipe(b"\0" * int(duration * 32000)),
        stderr=io.BytesIO(), poll=lambda: 0, wait=lambda timeout: 0,
    )
    monkeypatch.setattr(audio_capture.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(audio_capture.time, "time", lambda: clock.now)
    monkeypatch.setattr(audio_capture.AudioCapturer, "_get_ffmpeg_path", staticmethod(lambda: "ffmpeg"))
    chunks = queue.Queue()
    capturer = audio_capture.AudioCapturer(
        "https://example.invalid/live", str(root), chunks,
        initial_chunk_index=initial_index, initial_stream_elapsed=elapsed, write_full_audio=False,
    )
    capturer.run(stopped)
    return capturer, list(chunks.queue)


@pytest.mark.parametrize("duration, starts, durations", [
    (20, [1000], [20]),
    (45.5, [1000, 1020, 1040], [20, 20, 5.5]),
])
def test_capture_timestamps_follow_audio_start_and_sample_offsets(monkeypatch, tmp_path, duration, starts, durations):
    _, chunks = _capture(monkeypatch, tmp_path, start=1000, duration=duration)
    assert [chunk.wall_clock_start for chunk in chunks] == starts
    assert [chunk.duration for chunk in chunks] == durations
    records, _, pipeline = _run_pipeline(
        SimpleNamespace(name="test", transcribe_chunk=lambda chunk: [TranscriptSegment(1, 2, "语音")]),
        chunks,
    )
    assert [record["timestamp"] for record in records] == [
        time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value))
        for value in [1001, 1021, 1041][:len(starts)]
    ]
    assert pipeline.stats["successful_chunks"] == len(starts)


def test_reconnect_anchors_new_wall_clock_but_keeps_media_offsets(monkeypatch, tmp_path):
    first, chunks = _capture(monkeypatch, tmp_path, start=1000, duration=20.5)
    _, more = _capture(monkeypatch, tmp_path, start=1100, duration=21,
                       initial_index=first.chunk_index, elapsed=first.stream_elapsed)
    chunks += more
    assert [chunk.wall_clock_start for chunk in chunks] == [1000, 1020, 1100, 1120]
    assert [chunk.stream_elapsed_start for chunk in chunks] == [0, 20, 20.5, 40.5]
    assert [chunk.index for chunk in chunks] == [0, 1, 2, 3]


def test_manual_stop_retains_tail_with_audio_time(monkeypatch, tmp_path):
    _, chunks = _capture(monkeypatch, tmp_path, start=1000, duration=21.5, stop=True)
    assert [chunk.wall_clock_start for chunk in chunks] == [1000, 1020]
    assert [chunk.duration for chunk in chunks] == [20, 1.5]


def test_ffmpeg_startup_delay_is_excluded_from_audio_timeline(monkeypatch, tmp_path):
    _, chunks = _capture(monkeypatch, tmp_path, start=1000, startup_delay=7, duration=21.5)
    assert [chunk.wall_clock_start for chunk in chunks] == [1007, 1027]


def _chunk(index=0):
    return ChunkInfo(index, "unused.wav", 1000 + index * 20, index * 20, 20)


def _run_pipeline(engine, chunks):
    pending = queue.Queue()
    for chunk in chunks:
        pending.put(chunk)
    records, events = [], []
    pipeline = TranscriptionPipeline(pending, engine, records.append, 1000, ASRConfig(), on_event=events.append)
    pipeline.stop()
    pipeline.run()
    return records, events, pipeline


def _raise_decode(*args, **kwargs):
    raise RuntimeError("decoder failed")


def _engine(kind, monkeypatch, *, silence=False, late_failure=False):
    if kind == "whisper":
        engine = LocalWhisperEngine(ASRConfig())

        def decode(*args, **kwargs):
            if silence:
                return iter(()), None
            if late_failure:
                def segments():
                    yield SimpleNamespace(start=0, end=1, text="未完成的识别", avg_logprob=0)
                    raise RuntimeError("decoder failed")
                return segments(), None
            raise RuntimeError("decoder failed")

        engine._model = SimpleNamespace(transcribe=decode)
    else:
        engine = SherpaOnnxEngine(ASRConfig())
        engine.streaming_enabled = kind == "sherpa_streaming"
        monkeypatch.setattr(engine, "_read_wav", lambda path: [0.0])
        if engine.streaming_enabled:
            engine._online_stream = SimpleNamespace(accept_waveform=lambda rate, samples: None)
            engine._online = SimpleNamespace(
                is_ready=lambda stream: not silence, decode_stream=_raise_decode,
                is_endpoint=lambda stream: False,
            )
        else:
            # Keep the real VAD/recognizer orchestration; replace model I/O only.
            stream = SimpleNamespace(accept_waveform=lambda rate, samples: None)
            engine._recognizer = SimpleNamespace(create_stream=lambda: stream, decode_stream=_raise_decode)
            engine._segmenter = SimpleNamespace(split=lambda samples: [] if silence else [(0, 1, samples)])
    return engine


@pytest.mark.parametrize("kind", ["whisper", "sherpa", "sherpa_streaming"])
def test_decoder_errors_propagate_and_three_failures_abandon_pending(kind, monkeypatch):
    engine = _engine(kind, monkeypatch)
    records, events, pipeline = _run_pipeline(engine, [_chunk(index) for index in range(4)])
    assert pipeline.stats["failed_chunks"] == 3
    assert pipeline.stats["silent_chunks"] == 0
    assert pipeline.stats["successful_chunks"] == 0
    assert pipeline.stats["abandoned_chunks"] == 1
    assert records == []
    assert [event["fatal"] for event in events[:3]] == [False, False, True]
    assert events[2]["error"] == "decoder failed"


@pytest.mark.parametrize("kind", ["whisper", "sherpa", "sherpa_streaming"])
def test_real_silence_remains_silence(kind, monkeypatch):
    engine = _engine(kind, monkeypatch, silence=True)
    records, events, pipeline = _run_pipeline(engine, [_chunk()])
    assert pipeline.stats["silent_chunks"] == 1
    assert pipeline.stats["failed_chunks"] == 0
    assert records == []


@pytest.mark.parametrize("kind", ["whisper", "sherpa", "sherpa_streaming"])
def test_silence_resets_consecutive_failures(kind, monkeypatch):
    failing = _engine(kind, monkeypatch)
    silent = _engine(kind, monkeypatch, silence=True)

    def decode(chunk):
        return (silent if chunk.index == 1 else failing).transcribe_chunk(chunk)

    records, events, pipeline = _run_pipeline(
        SimpleNamespace(name=kind, transcribe_chunk=decode), [_chunk(index) for index in range(4)],
    )
    assert [event["kind"] for event in events] == ["failed", "silence", "failed", "failed"]
    assert all(not event["fatal"] for event in events)
    assert pipeline.stats["failed_chunks"] == 3
    assert pipeline.stats["abandoned_chunks"] == 0


def test_whisper_generator_error_cannot_publish_partial_success(monkeypatch):
    engine = _engine("whisper", monkeypatch, late_failure=True)
    records, events, pipeline = _run_pipeline(engine, [_chunk()])
    assert pipeline.stats["failed_chunks"] == 1
    assert pipeline.stats["successful_chunks"] == 0
    assert pipeline.stats["silent_chunks"] == 0
    assert records == []


def test_pipeline_generator_error_cannot_publish_partial_success():
    def decode(chunk):
        yield TranscriptSegment(0, 1, "未完成的识别")
        raise RuntimeError("decoder failed")

    records, events, pipeline = _run_pipeline(SimpleNamespace(name="generator", transcribe_chunk=decode), [_chunk()])
    assert pipeline.stats["failed_chunks"] == 1
    assert pipeline.stats["successful_chunks"] == 0
    assert records == []

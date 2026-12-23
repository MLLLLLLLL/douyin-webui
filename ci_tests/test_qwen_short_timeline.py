# coding: utf-8
"""qwen 短音频直传路径：时间轴必须覆盖真实音频时长，而不是按文本长度估算。"""

from __future__ import annotations

import pytest

from services.asr.pcm_chunk import BYTES_PER_SECOND, build_wav
from services.asr.providers.qwen_audio_flash import QwenAudioFlashEngine


def test_short_audio_timeline_covers_real_duration(tmp_path, monkeypatch):
    seconds = 1.5
    wav = tmp_path / "short.wav"
    wav.write_bytes(build_wav(b"\0" * int(seconds * BYTES_PER_SECOND)))

    engine = QwenAudioFlashEngine(api_key="sk-test")
    monkeypatch.setattr(engine, "_request", lambda *args, **kwargs: "第一句话。第二句话。")

    records = list(engine.transcribe_file(str(wav)))

    assert records
    assert records[0].start_sec == 0.0
    assert records[-1].end_sec == pytest.approx(seconds, abs=1e-6)
    starts = [record.start_sec for record in records]
    ends = [record.end_sec for record in records]
    assert starts == sorted(starts)
    assert ends == sorted(ends)
    assert all(0.0 <= value <= seconds for value in starts + ends)

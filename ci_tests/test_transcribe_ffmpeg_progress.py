# coding: utf-8
"""T5：ffmpeg -progress 的 out_time_ms 实为微秒；同一进度块内优先 out_time_us，避免进度瞬间 100%。"""

from __future__ import annotations

import pytest

from services.transcribe import media_tools


def test_out_time_ms_is_microseconds():
    calls = []
    # 实测 ffmpeg 对 2 秒输入输出 out_time_ms=2000000（微秒，历史命名遗留）→ 2.0 s / 10.0 s
    media_tools._handle_progress_line(b"out_time_ms=2000000\n", 10.0, calls.append)
    assert calls == [pytest.approx(0.2)]


def test_out_time_us_unchanged():
    calls = []
    media_tools._handle_progress_line(b"out_time_us=5000000\n", 10.0, calls.append)
    assert calls == [pytest.approx(0.5)]


def test_prefers_out_time_us_when_both_present():
    calls = []
    seen: set[str] = set()
    media_tools._handle_progress_line(b"out_time_us=2000000\n", 10.0, calls.append, seen)
    media_tools._handle_progress_line(b"out_time_ms=2000000\n", 10.0, calls.append, seen)
    assert calls == [pytest.approx(0.2)]  # ms 行被忽略，只回调一次


def test_out_time_ms_alone_still_reports_when_us_absent():
    calls = []
    seen: set[str] = set()
    media_tools._handle_progress_line(b"out_time_ms=2000000\n", 10.0, calls.append, seen)
    assert calls == [pytest.approx(0.2)]  # 老版本 ffmpeg 只有 out_time_ms 时仍有进度


class _LineStream:
    def __init__(self, lines):
        self._it = iter(lines)

    def readline(self):
        try:
            return next(self._it)
        except StopIteration:
            return b""

    def read(self):
        return b""

    def close(self):
        pass


def test_extract_progress_advances_gradually_not_jumping_to_full(monkeypatch, tmp_path):
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: "/bin/ffmpeg")
    progress: list[float] = []

    class _FakePopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            # 模拟真实 ffmpeg 对 4 秒媒体输出的三个进度块（us/ms 同值、均为微秒）
            self.stdout = _LineStream([
                b"out_time_us=1000000\n", b"out_time_ms=1000000\n", b"out_time=00:00:01.000000\n", b"progress=continue\n",
                b"out_time_us=2000000\n", b"out_time_ms=2000000\n", b"out_time=00:00:02.000000\n", b"progress=continue\n",
                b"out_time_us=4000000\n", b"out_time_ms=4000000\n", b"out_time=00:00:04.000000\n", b"progress=end\n",
            ])
            self.stderr = _LineStream([])
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(media_tools.subprocess, "Popen", _FakePopen)
    media_tools.extract_audio("in.mp4", str(tmp_path / "a.wav"), progress_cb=progress.append, duration=4.0)

    # 修复前：第一块的 out_time_ms 被放大 1000 倍夹到 1.0 → [0.25, 1.0, 0.5, 1.0, 1.0, 1.0, 1.0]
    assert all(p < 1.0 for p in progress[:2])
    assert progress == [pytest.approx(0.25), pytest.approx(0.5), pytest.approx(1.0), pytest.approx(1.0)]

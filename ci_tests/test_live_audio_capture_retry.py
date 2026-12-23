# coding=utf-8
"""T3:音频采集重试预算按连续失败计算;稳定运行 60 秒后失败不再累计。"""
from __future__ import annotations

from dy_live import server as live_server
from dy_live.audio_capture import StreamExpiredError


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_live() -> live_server.DouyinLive:
    auth = type("FakeAuth", (), {"cookie_str": ""})()
    live = live_server.DouyinLive("123", auth, enable_transcribe=True, monitor_id="alpha")
    live._get_audio_stream_url = lambda log_error=True: "https://example.invalid/stream.flv"
    live._log = lambda *_args, **_kwargs: None
    return live


def _install_fake_capturer(monkeypatch, clock: _FakeClock, run_seconds: list[float]) -> list[float]:
    """每次 capturer.run() 弹出一个脚本值:把假时钟前进该秒数后抛 StreamExpiredError。
    脚本耗尽后 run() 正常返回(相当于收到 stop 事件)。返回已执行的运行时长列表。"""
    runs: list[float] = []

    class _FakeCapturer:
        def __init__(self, **kwargs) -> None:
            self.chunk_index = kwargs.get("initial_chunk_index", 0)
            self.stream_elapsed = kwargs.get("initial_stream_elapsed", 0.0)

        def run(self, stop_event) -> None:
            if not run_seconds:
                return
            seconds = run_seconds.pop(0)
            runs.append(seconds)
            clock.advance(seconds)
            raise StreamExpiredError("ffmpeg exited with code 1")

    monkeypatch.setattr(live_server, "AudioCapturer", _FakeCapturer)
    monkeypatch.setattr(live_server, "_audio_monotonic", clock, raising=False)
    monkeypatch.setattr(live_server.time, "sleep", lambda *_args, **_kwargs: None)
    return runs


def test_next_consecutive_failures_resets_after_stable_run():
    assert live_server._next_consecutive_failures(4, 61.0) == 0
    assert live_server._next_consecutive_failures(4, 59.9) == 5
    assert live_server._next_consecutive_failures(0, 0.0) == 1
    assert live_server._next_consecutive_failures(2, 10.0, stable_seconds=5.0) == 0


def test_stable_run_resets_retry_budget(monkeypatch):
    clock = _FakeClock()
    # 4 次瞬时失败 → 1 次运行 61 秒后失败 → 再 4 次瞬时失败 → 正常停止
    runs = _install_fake_capturer(monkeypatch, clock, [0.0, 0.0, 0.0, 0.0, 61.0, 0.0, 0.0, 0.0, 0.0])
    live = _make_live()

    live._audio_capture("alpha")

    assert len(runs) == 9, "稳定运行归零后,后 4 次失败不应触发放弃"
    assert live._transcribe_status == "idle"
    assert "最大重试次数" not in live._asr_diag["last_error"]
    assert live._asr_diag["attempts"] == 10


def test_five_consecutive_instant_failures_give_up(monkeypatch):
    clock = _FakeClock()
    runs = _install_fake_capturer(monkeypatch, clock, [0.0] * 6)
    live = _make_live()

    live._audio_capture("alpha")

    assert len(runs) == 5, "第 6 次采集不应再启动"
    assert live._transcribe_status == "error"
    assert "最大重试次数" in live._asr_diag["last_error"]
    assert live._asr_diag["attempts"] == 5

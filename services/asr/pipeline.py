"""转写管线：消费分片 → 转写 → 对齐时间 → 写日志"""

import queue
import threading
import time
from typing import Callable, Optional

from loguru import logger

from .base import ASREngine
from .config import ASRConfig


class TranscriptionPipeline(threading.Thread):
    """ASR 转写管线线程（daemon）。
    
    从 chunk_queue 消费分片，调用 engine 转写，对齐时间戳后通过 log_fn 写日志。
    """

    def __init__(
        self,
        chunk_queue: queue.Queue,
        engine: ASREngine,
        log_fn: Callable,
        stream_start_wall: float,
        cfg: ASRConfig,
        name: str = "asr-pipeline",
        release_chunk: Optional[Callable] = None,
        on_event: Optional[Callable] = None,
    ):
        super().__init__(name=name, daemon=True)
        self.chunk_queue = chunk_queue
        self.engine = engine
        self.log_fn = log_fn
        self.stream_start_wall = stream_start_wall
        self.cfg = cfg
        self.release_chunk = release_chunk
        self.on_event = on_event
        self._stop_event = threading.Event()
        self._processed_count = 0
        self._stats_lock = threading.Lock()
        self._counts = {key: 0 for key in ("successful_chunks", "silent_chunks", "failed_chunks",
                                          "dropped_chunks", "abandoned_chunks")}
        self._in_flight = False
        self._drain_deadline = None
        self._producer_thread = None
        self._abort_remaining = False
        self._consecutive_failures = 0

    def stop(self, max_seconds: float | None = None, producer_thread=None):
        if producer_thread is not None:
            self._producer_thread = producer_thread
        if max_seconds is not None and self._drain_deadline is None:
            self._drain_deadline = time.monotonic() + max_seconds
        self._stop_event.set()

    @property
    def processed_count(self) -> int:
        return self._processed_count

    @property
    def stats(self) -> dict:
        with self._stats_lock:
            return {**self._counts, "processed_chunks": self._processed_count,
                    "queued_chunks": self.chunk_queue.qsize(), "in_flight_chunks": int(self._in_flight)}

    def _emit(self, kind, chunk, *, error="", code="", fatal=False):
        counter = {"success": "successful_chunks", "silence": "silent_chunks", "failed": "failed_chunks",
                   "dropped": "dropped_chunks", "abandoned": "abandoned_chunks"}.get(kind)
        with self._stats_lock:
            if counter:
                self._counts[counter] += 1
            if kind in {"success", "silence"}:
                self._processed_count += 1
        if self.on_event:
            try:
                self.on_event({"kind": kind, "index": chunk.index,
                               "start_offset": chunk.stream_elapsed_start, "duration": chunk.duration,
                               "error": error, "code": code, "fatal": fatal, "stats": self.stats})
            except Exception as exc:
                logger.warning(f"[ASR] 更新转写状态失败: {exc}")

    def _discard(self, chunk, kind, reason):
        self._emit(kind, chunk, error=reason)
        self._release_chunk(chunk)

    def abandon_pending(self) -> int:
        """Account for leftovers only after the producer and consumer have exited."""
        if self.is_alive() or (self._producer_thread is not None and self._producer_thread.is_alive()):
            raise RuntimeError("音频工作线程仍在运行，不能放弃队列")
        removed = 0
        while True:
            try:
                chunk = self.chunk_queue.get_nowait()
            except queue.Empty:
                return removed
            self._discard(chunk, "abandoned", "识别管线已退出，分片未完成")
            removed += 1

    def _release_chunk(self, chunk) -> None:
        if self.release_chunk is not None:
            try:
                self.release_chunk(chunk)
            except Exception as exc:
                logger.warning(f"[ASR] 清理音频分片 {chunk.index} 失败: {exc}")

    def run(self):
        logger.info("[ASR] 转写管线启动")
        # A timed-out producer join does not mean production has ended. Keep
        # accepting its tail, recognizing or abandoning it within the budget.
        # Check producer liveness before queue emptiness: once it is dead,
        # its last put has happened and no future tail can race this check.
        while (not self._stop_event.is_set()
               or (self._producer_thread is not None and self._producer_thread.is_alive())
               or not self.chunk_queue.empty()):
            try:
                chunk = self.chunk_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            # 积压保护：队列 > 3 时丢弃最旧分片
            if not self._stop_event.is_set() and self.chunk_queue.qsize() > 3:
                try:
                    # 丢弃当前分片，取最新的
                    self._discard(chunk, "dropped", "识别积压，分片已丢弃")
                    while self.chunk_queue.qsize() > 1:
                        dropped = self.chunk_queue.get_nowait()
                        logger.warning(f"[ASR] 丢弃积压分片 {dropped.index}")
                        self._discard(dropped, "dropped", "识别积压，分片已丢弃")
                    chunk = self.chunk_queue.get_nowait()
                except queue.Empty:
                    continue

            if self._abort_remaining or (self._drain_deadline is not None and time.monotonic() >= self._drain_deadline):
                self._discard(chunk, "abandoned", "停止或识别异常，分片未完成")
                continue
            with self._stats_lock:
                self._in_flight = True
            try:
                # Fully consume lazy decoders before publishing any result: a
                # generator can yield text and then fail on the same chunk.
                segments = list(self.engine.transcribe_chunk(chunk))
                written = 0
                for segment_index, seg in enumerate(segments):
                    if not seg.text.strip():
                        continue
                    abs_start = chunk.wall_clock_start + seg.start
                    record = {
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(abs_start)),
                        "entry_id": f"asr-{chunk.index:08d}-{segment_index:04d}",
                        "message_action": "语音", "message_content": seg.text,
                        "start_offset": chunk.stream_elapsed_start + seg.start,
                        "duration": max(0.01, float(seg.end) - float(seg.start)),
                        "confidence": seg.confidence, "draft_flag": True, "engine": self.engine.name,
                    }
                    if self.log_fn(record) is False:
                        raise RuntimeError("识别文字未能保存")
                    written += 1
                self._consecutive_failures = 0
                self._emit("success" if written else "silence", chunk)
            except Exception as exc:
                self._consecutive_failures += 1
                code = getattr(exc, "code", "recognition_failed")
                fatal = code == "authentication_failed" or self._consecutive_failures >= 3
                if fatal:
                    self._abort_remaining = True
                logger.warning(f"[ASR] 分片 {chunk.index} 转写失败: {exc}")
                self._emit("failed", chunk, error=str(exc)[:200], code=code, fatal=fatal)
            finally:
                with self._stats_lock:
                    self._in_flight = False
                self._release_chunk(chunk)

        logger.info(f"[ASR] 转写管线停止，已处理 {self._processed_count} 分片")

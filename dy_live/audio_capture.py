# coding: utf-8
"""ffmpeg 拉流 → PCM 分片 + 完整录音。

职责边界
--------
- 仅处理音频流（视频流被 ffmpeg ``-vn`` 丢弃）。
- 产出 16kHz/16bit/mono 的 WAV 分片，并写入 ``chunk_queue``。
- 本地精转模式将 PCM 数据追加写入 ``full_audio.pcm``，精转前封装为
  ``full_audio.wav``；云端模式只生成待识别的临时分片。
- 流地址过期时抛出 ``StreamExpiredError``，由上层重新获取地址并重启。
"""

from __future__ import annotations

import json
import queue
import re
import stat
import subprocess
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from loguru import logger

_CLOUD_AUDIO_MARKER = ".cloud-audio.json"


def is_link_or_reparse(path: Path) -> bool:
    attrs = getattr(path.lstat(), "st_file_attributes", 0)
    return path.is_symlink() or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def mark_cloud_audio(audio_dir: str | Path, monitor_id: str) -> None:
    root = Path(audio_dir)
    root.mkdir(parents=True, exist_ok=True)
    if is_link_or_reparse(root):
        raise ValueError("拒绝在链接音频目录写入归属标记")
    marker = root / _CLOUD_AUDIO_MARKER
    if marker.exists() and is_link_or_reparse(marker):
        raise ValueError("音频归属标记不能为链接")
    marker.write_text(json.dumps({"engine": "cloud", "monitor_id": monitor_id}), encoding="utf-8")


def cleanup_marked_cloud_audio(audio_dir: str | Path, monitor_id: str) -> int:
    root = Path(audio_dir)
    for directory in (root.parent.parent, root.parent, root):
        if not directory.exists() or is_link_or_reparse(directory):
            raise ValueError("音频场次目录无效或包含链接")
    marker = root / _CLOUD_AUDIO_MARKER
    if not marker.is_file() or is_link_or_reparse(marker) or marker.stat().st_size > 4096:
        raise ValueError("云端音频目录缺少有效归属标记")
    owner = json.loads(marker.read_text(encoding="utf-8"))
    if owner != {"engine": "cloud", "monitor_id": monitor_id}:
        raise ValueError("云端音频归属标记与场次不匹配")
    removed = cleanup_audio_files(root)
    marker.unlink()
    try:
        root.rmdir()
    except OSError:
        pass
    return removed


def cleanup_audio_files(audio_dir: str | Path, chunk_path: str | Path | None = None) -> int:
    """Delete only this session's known audio files, without recursive deletion."""
    if not str(audio_dir).strip():
        raise ValueError("音频目录不能为空")
    root = Path(audio_dir)
    if not root.exists():
        return 0
    root_stat = root.lstat()
    is_reparse_point = getattr(root_stat, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if root.is_symlink() or is_reparse_point:
        raise ValueError("拒绝清理链接或挂载点形式的音频目录")
    resolved_root = root.resolve()
    candidates = [Path(chunk_path)] if chunk_path is not None else list(root.iterdir())
    removed = 0
    for path in candidates:
        if path.parent.resolve() != resolved_root:
            raise ValueError("音频文件不在当前场次目录内")
        is_chunk = re.fullmatch(r"chunk_\d+\.wav", path.name) is not None
        if not is_chunk and (chunk_path is not None or path.name not in {
            "full_audio.pcm", "full_audio.wav", "full_audio.wav.tmp",
        }):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        path.unlink()
        removed += 1
    if chunk_path is None:
        try:
            root.rmdir()  # Only remove an empty directory; leave other contents intact.
        except OSError:
            pass
    return removed


def _redact_url(url: str) -> str:
    """脱敏拉流地址：仅保留 scheme + host + path，丢弃 query 部分。

    douyin 拉流 URL 的 query 中携带 ``k=``（签名）、``t=``（时间戳令牌）、
    ``unique_id=`` 等临时拉流凭据，直接写入日志会落盘泄露，因此写日志前
    必须统一经本函数处理。
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except Exception:
        pass
    # 解析失败（或非 http(s) 地址）时退化为按 ? 截断，同样保证不含 query
    return url.split("?", 1)[0]


class StreamExpiredError(Exception):
    """流地址已过期，需要调用方重新获取拉流地址并重启 ``AudioCapturer``。"""
    pass


class AudioCapturer:
    """ffmpeg 拉流 → PCM 分片，可选保存完整录音以供本地精转。

    参数
    ----------
    stream_url : str
        拉流地址（FLV 或 HLS）。
    audio_dir : str
        分片和完整录音的输出目录。
    chunk_queue : queue.Queue
        分片产出队列，用于将 ``ChunkInfo`` 传递给转录管线。
    chunk_duration : int
        每个分片的理想时长（秒），默认 20。
    use_hls : bool
        是否使用 HLS 协议（影响 ffmpeg 参数）。默认 ``False``。
    write_full_audio : bool
        是否同时保存完整 PCM 录音。云端直播转写关闭此项。
    """

    def __init__(
        self,
        stream_url: str,
        audio_dir: str,
        chunk_queue: queue.Queue,
        chunk_duration: int = 20,
        use_hls: bool = False,
        initial_chunk_index: int = 0,
        initial_stream_elapsed: float = 0.0,
        progress_callback: Callable[[int, float], None] | None = None,
        write_full_audio: bool = True,
    ) -> None:
        self.stream_url = stream_url
        self.audio_dir = Path(audio_dir)
        self.chunk_queue = chunk_queue
        self.chunk_duration = chunk_duration
        self.use_hls = use_hls
        self.full_pcm_path = self.audio_dir / "full_audio.pcm"
        self.full_wav_path = self.audio_dir / "full_audio.wav"

        self._chunk_index = max(0, int(initial_chunk_index))
        self._stream_elapsed = max(0.0, float(initial_stream_elapsed))
        self._next_chunk_wall_start: float | None = None
        self._progress_callback = progress_callback
        self.write_full_audio = write_full_audio

        # 延迟导入解决循环依赖
        from services.asr.base import ChunkInfo as _ChunkInfo
        self._ChunkInfo = _ChunkInfo

    # ── ffmpeg 路径查找 ─────────────────────────────────────

    @staticmethod
    def _get_ffmpeg_path() -> str:
        """返回 ffmpeg 可执行路径。

        优先从项目内嵌目录查找，回退到 ``ffmpeg``（要求已加入 PATH）。
        """
        try:
            from utils.ffmpeg import find_ffmpeg

            path = find_ffmpeg()
            if path:
                return path
        except Exception:
            pass
        return "ffmpeg"

    # ── ffmpeg 命令构造 ────────────────────────────────────

    def _build_ffmpeg_cmd(self, ffmpeg_path: str) -> list[str]:
        """构造 ffmpeg 命令，输出 16kHz/16bit/mono PCM 到 stdout。

        HLS 流额外添加 ``-protocol_whitelist`` 以允许 HTTPS 等协议。
        """
        cmd = [ffmpeg_path, "-y"]

        if self.use_hls:
            cmd += [
                "-protocol_whitelist",
                "file,http,https,tcp,tls,crypto",
            ]

        cmd += [
            "-i", self.stream_url,
            "-vn",                     # 无视频
            "-acodec", "pcm_s16le",    # 16-bit signed LE PCM
            "-ar", "16000",            # 16 kHz
            "-ac", "1",                # 单声道
            "-f", "s16le",             # raw PCM 格式
            "-loglevel", "warning",
            "-",                       # 输出到 stdout
        ]
        return cmd

    # ── 分片持久化 ──────────────────────────────────────────

    def _save_chunk(self, pcm_data: bytes, chunk_duration: float) -> None:
        """将 PCM 数据写入分片 WAV 文件并加入 ``chunk_queue``。

        ``write_full_audio`` 开启时追加到 ``full_audio.pcm``，完整 WAV 在
        本地精转前统一封装。
        """
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        chunk_path = self.audio_dir / f"chunk_{self._chunk_index:04d}.wav"
        # Advance on the PCM timeline, independently of queue/write delays.
        if self._next_chunk_wall_start is None:
            self._next_chunk_wall_start = time.time() - chunk_duration
        wall_clock_start = self._next_chunk_wall_start

        # 写 WAV 头 + PCM 数据
        with wave.open(str(chunk_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # 16-bit = 2 bytes
            wf.setframerate(16000)
            wf.writeframes(pcm_data)

        # 追加到完整原始音频；重连后的 AudioCapturer 也可继续追加。
        if self.write_full_audio:
            with open(str(self.full_pcm_path), "ab") as f:
                f.write(pcm_data)

        info = self._ChunkInfo(
            index=self._chunk_index,
            path=str(chunk_path),
            wall_clock_start=wall_clock_start,
            stream_elapsed_start=self._stream_elapsed,
            duration=chunk_duration,
        )
        self.chunk_queue.put(info)
        self._chunk_index += 1
        self._stream_elapsed += chunk_duration
        self._next_chunk_wall_start += chunk_duration
        if self._progress_callback is not None:
            self._progress_callback(self._chunk_index, self._stream_elapsed)

    @property
    def chunk_index(self) -> int:
        return self._chunk_index

    @property
    def stream_elapsed(self) -> float:
        return self._stream_elapsed

    @staticmethod
    def finalize_full_wav(audio_dir: str) -> str:
        """将累计的 16 kHz / 16-bit / mono PCM 封装为有效 WAV。

        返回 WAV 路径；尚未采集到音频时返回空字符串。保留 PCM 原始文件，
        使流地址刷新后的多个采集器能够无损续写。
        """
        audio_path = Path(audio_dir)
        pcm_path = audio_path / "full_audio.pcm"
        wav_path = audio_path / "full_audio.wav"
        if not pcm_path.is_file() or pcm_path.stat().st_size == 0:
            return ""

        temp_path = wav_path.with_suffix(".wav.tmp")
        with pcm_path.open("rb") as source, wave.open(str(temp_path), "wb") as target:
            target.setnchannels(1)
            target.setsampwidth(2)
            target.setframerate(16000)
            while data := source.read(1024 * 1024):
                target.writeframes(data)
        temp_path.replace(wav_path)
        return str(wav_path)

    # ── 主循环 ──────────────────────────────────────────────

    def run(self, stop_event: threading.Event) -> None:
        """阻塞运行：启动 ffmpeg 子进程，持续读取 PCM stdout 数据。

        累计满 ``chunk_duration`` 时写入分片；ffmpeg 退出或 ``stop_event``
        被设置时结束循环。

        异常处理：
        - ffmpeg 非零退出且未停顿时抛出 ``StreamExpiredError``。
        - 其他异常同样包装为 ``StreamExpiredError``。
        """
        ffmpeg_path = self._get_ffmpeg_path()
        cmd = self._build_ffmpeg_cmd(ffmpeg_path)
        # A2:拉流地址 query 含签名凭据（k=/t=/unique_id= 等），info 日志统一脱敏
        log_cmd = [_redact_url(arg) if arg.startswith(("http://", "https://")) else arg for arg in cmd]
        logger.info(f"[语音] ffmpeg 命令: {' '.join(log_cmd)}")

        # PCM 16kHz/16bit/mono = 32000 bytes/sec
        bytes_per_chunk = int(self.chunk_duration * 32000)
        buf = bytearray()
        self._next_chunk_wall_start = None

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # 管道传输的是 PCM 字节，显式关闭文本模式，避免任何 Popen 包装层
            # 按 UTF-8 解码二进制（ExecJS 的 UTF-8 补丁只作用于 execjs 运行时）。
            encoding=None,
        )

        # ── 后台读线程 ────────────────────────────────────────
        # A1-2:阻塞的 proc.stdout.read() 无法被 stop_event 中断；改为后台线程
        # 阻塞读 + 主循环 queue.get(timeout) 轮询，stop_event 置位后即使 ffmpeg
        # 无输出，也能在约 0.1 秒内退出循环并进入清理流程。
        out_queue: "queue.Queue[bytes | None]" = queue.Queue()

        def _read_stdout() -> None:
            """后台线程持续读 stdout 管道，数据放入队列，EOF 时放入 None 哨兵。"""
            try:
                while True:
                    chunk = proc.stdout.read(4096)  # type: ignore[union-attr]
                    if not chunk:
                        break
                    if self._next_chunk_wall_start is None:
                        # Anchor at the reader before its queue can accumulate.
                        # Exclude connection startup and the first block's audio
                        # duration; subsequent chunks advance by sample duration.
                        self._next_chunk_wall_start = time.time() - len(chunk) / 32000.0
                    out_queue.put(chunk)
            except Exception:
                pass
            finally:
                out_queue.put(None)

        reader_thread = threading.Thread(
            target=_read_stdout, daemon=True, name="audio-capture-stdout-reader"
        )

        # ── stderr 排空线程 ───────────────────────────────────
        # A1-1:ffmpeg -loglevel warning 在流异常/反复断连时告警激增，若主流程
        # 不消费 stderr，64KB 管道缓冲写满后 ffmpeg 阻塞 → stdout 停止 → 主循环
        # 永久卡死。起独立线程持续排空并缓存最近若干行（供退出码诊断），
        # 确保 stderr 永不积压（同 server.py S6 修复思路的增强版）。
        stderr_lines: deque = deque(maxlen=20)

        def _drain_stderr() -> None:
            """后台线程持续读取 stderr，仅缓存最近若干行供诊断。"""
            try:
                for line in proc.stderr:  # type: ignore[union-attr]
                    stderr_lines.append(line)
            except Exception:
                pass

        drain_thread = threading.Thread(
            target=_drain_stderr, daemon=True, name="audio-capture-stderr-drain"
        )
        reader_thread.start()
        drain_thread.start()

        try:
            while not stop_event.is_set():
                try:
                    chunk = out_queue.get(timeout=0.1)
                except queue.Empty:
                    # 读线程已退出且无残留数据时视为 EOF，避免死等哨兵
                    if not reader_thread.is_alive() and out_queue.empty():
                        break
                    continue
                if chunk is None:
                    break
                buf.extend(chunk)
                while len(buf) >= bytes_per_chunk:
                    pcm_chunk = buf[:bytes_per_chunk]
                    buf = buf[bytes_per_chunk:]
                    self._save_chunk(bytes(pcm_chunk), float(self.chunk_duration))

            # Stop ffmpeg first, then preserve PCM already delivered to its reader.
            if stop_event.is_set():
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                reader_thread.join(timeout=2)
                while True:
                    try:
                        remaining = out_queue.get_nowait()
                    except queue.Empty:
                        break
                    if remaining is not None:
                        buf.extend(remaining)
                while len(buf) >= bytes_per_chunk:
                    self._save_chunk(bytes(buf[:bytes_per_chunk]), float(self.chunk_duration))
                    del buf[:bytes_per_chunk]
            # Preserve the final partial chunk for manual stop as well as EOF.
            if buf:
                actual_duration = len(buf) / 32000.0
                self._save_chunk(bytes(buf), actual_duration)

            # 检查 ffmpeg 退出码
            ret = proc.wait(timeout=5)
            # 进程已回收、管道写入端已关闭，排空线程读到 EOF 后很快结束，
            # 短暂等待以拿到完整的 stderr 诊断信息
            drain_thread.join(timeout=2)
            if ret != 0 and not stop_event.is_set():
                stderr_text = "\n".join(
                    line.decode("utf-8", errors="replace").rstrip()
                    for line in stderr_lines
                )[-500:]
                logger.warning(f"[语音] ffmpeg 退出码 {ret}: {stderr_text}")
                raise StreamExpiredError(f"ffmpeg exited with code {ret}")

        except StreamExpiredError:
            raise
        except Exception as e:
            if not stop_event.is_set():
                logger.error(f"[语音] audio_capture 异常: {e}")
                raise StreamExpiredError(str(e))
        finally:
            # A1-4:异常/停止路径先 terminate 再 wait() 回收；超时升级 kill 并再次
            # wait()，确保子进程一定被回收（管道随之关闭，后台读线程自然退出）
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            reader_thread.join(timeout=2)
            drain_thread.join(timeout=2)

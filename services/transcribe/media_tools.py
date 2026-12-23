# coding: utf-8
"""音频转写 —— 媒体工具：ffmpeg/ffprobe 定位、预检、音频提取与磁盘估算。


所有子进程调用均使用参数数组 + ``shell=False``，避免命令注入；
Windows 下关闭控制台窗口，避免弹出黑框。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .models import (
    ExtractorNotReadyError,
    InvalidMediaError,
    NoAudioStreamError,
    TranscribeError,
)

# 项目根目录下的内嵌二进制目录（services/transcribe/media_tools.py -> 项目根）
_BUNDLED_BIN_DIR = Path(__file__).resolve().parents[2] / "third_party" / "bin"

# 单声道 16kHz 16bit PCM 的采样字节数
_SAMPLE_RATE = 16000
_BYTES_PER_SAMPLE = 2
_WAV_HEADER_BYTES = 44


def _win_flags() -> dict:
    """Windows 下创建子进程时避免弹出控制台窗口。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _sanitize_error_text(text: str, path: str = "") -> str:
    """脱敏子进程错误信息中的本地路径（V2 §15：错误脱敏）。

    替换输入路径本身，并对常见绝对路径模式（Windows 盘符、``/home``、``/Users`` 等）
    做掩码，避免把内部路径泄露给前端。
    """
    if not text:
        return ""
    result = text
    if path:
        result = result.replace(path, "<path>")
        base = os.path.basename(path.rstrip("\\/"))
        # 仅替换较长的文件名，避免把常见单词误掩码
        if len(base) >= 4:
            result = result.replace(base, "<path>")
    result = re.sub(r"[A-Za-z]:[\\/][^\s'\"]{1,200}", "<path>", result)
    result = re.sub(r"/(?:home|Users|user)/[^\s'\"]{1,200}", "<path>", result)
    return result


def find_media_tool(name: str) -> Optional[str]:
    """定位媒体工具（``ffmpeg`` / ``ffprobe``）。

    查找顺序（V2 §8.1）：
    1. 系统 PATH（``shutil.which``）
    2. ``third_party/bin/<name>.exe``（Windows）
    3. ``third_party/bin/<name>``

    返回可执行文件绝对路径，未找到返回 ``None``。
    """
    system = shutil.which(name)
    if system:
        return system
    for candidate in (_BUNDLED_BIN_DIR / f"{name}.exe", _BUNDLED_BIN_DIR / name):
        if candidate.is_file():
            return str(candidate)
    return None


def probe_media(path: str) -> dict:
    """ffprobe 预检媒体文件（V2 §8.2）。

    返回 ``{"duration": float|None, "has_audio": bool, "size": int, "format": str}``。
    无音频轨道、文件损坏或 ffprobe 不可用时抛异常。
    """
    ffprobe = find_media_tool("ffprobe")
    if not ffprobe:
        raise ExtractorNotReadyError("未找到 ffprobe 可执行文件，请安装或放置到 third_party/bin")

    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=30, **_win_flags())
    except FileNotFoundError as e:
        raise ExtractorNotReadyError(f"ffprobe 无法执行: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise InvalidMediaError("媒体预检超时（ffprobe 超过 30 秒未返回）") from e

    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise InvalidMediaError(f"媒体预检失败（文件可能已损坏）: {_sanitize_error_text(stderr, path)}")

    try:
        data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError) as e:
        raise InvalidMediaError("ffprobe 输出解析失败") from e

    streams = data.get("streams") or []
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    if not has_audio:
        raise NoAudioStreamError("媒体不包含音频轨道")

    fmt = data.get("format") or {}
    duration = fmt.get("duration")
    if duration is None:
        for s in streams:
            if s.get("codec_type") == "audio":
                duration = s.get("duration")
                break
    try:
        duration = float(duration) if duration is not None else None
    except (ValueError, TypeError):
        duration = None

    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0

    return {
        "duration": duration,
        "has_audio": has_audio,
        "size": size,
        "format": fmt.get("format_name") or "",
    }


def estimate_wav_bytes(duration_sec: float) -> int:
    """估算 16kHz/16bit/mono WAV 文件字节数（V2 §8.4）。

    公式：``duration * 16000 * 2 + WAV header``。
    """
    if not duration_sec or duration_sec <= 0:
        return _WAV_HEADER_BYTES
    return int(duration_sec * _SAMPLE_RATE * _BYTES_PER_SAMPLE) + _WAV_HEADER_BYTES


def wav_duration_from_bytes(size_bytes: Optional[int]) -> Optional[float]:
    """按 16kHz/16bit/mono 从 WAV 字节数反推时长（秒）——``estimate_wav_bytes`` 的逆运算。

    仅对本模块 ``extract_audio`` 的产物成立（ffmpeg 可能多写几十字节 LIST 元数据块，
    误差 < 2 ms，可忽略）。字节数未知或不足一个 WAV 头时返回 ``None``。
    """
    if size_bytes is None or size_bytes <= _WAV_HEADER_BYTES:
        return None
    return (size_bytes - _WAV_HEADER_BYTES) / float(_SAMPLE_RATE * _BYTES_PER_SAMPLE)


def _handle_progress_line(
    line: bytes,
    duration: Optional[float],
    progress_cb: Optional[Callable],
    seen_keys: Optional[set] = None,
) -> None:
    """解析 ffmpeg ``-progress`` 的一行 key=value，换算为 0.0~1.0 进度。

    ffmpeg 的 ``out_time_us`` 与 ``out_time_ms`` **都是微秒**（``_ms`` 为历史命名遗留，
    实测 2 秒输入输出 ``out_time_ms=2000000``）。传入 ``seen_keys`` 时优先 ``out_time_us``：
    一旦见过 ``out_time_us``，后续 ``out_time_ms`` 行直接忽略，避免同一进度块回调两次；
    只有 ``out_time_ms`` 的老版本 ffmpeg 仍能得到进度。
    """
    if progress_cb is None or not duration or duration <= 0:
        return
    try:
        text = line.decode("utf-8", errors="replace").strip()
    except Exception:
        return
    if "=" not in text:
        return
    key, _, value = text.partition("=")
    if key == "out_time_us":
        if seen_keys is not None:
            seen_keys.add(key)
    elif key == "out_time_ms":
        if seen_keys is not None and "out_time_us" in seen_keys:
            return
    else:
        return
    try:
        secs = float(value) / 1_000_000.0
    except ValueError:
        return
    progress_cb(min(1.0, max(0.0, secs / duration)))


def _terminate(proc: subprocess.Popen) -> None:
    """协作式终止 ffmpeg：先 terminate，3 秒未退出再 kill（V2 §5.3）。"""
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def extract_audio(
    input_path: str,
    output_path: str,
    progress_cb: Optional[Callable[[float], None]] = None,
    cancel_event=None,
    duration: Optional[float] = None,
    register_proc: Optional[Callable[[Optional[object]], None]] = None,
) -> None:
    """用 ffmpeg 提取第一条音轨为 16kHz/16bit/mono WAV（V2 §8.3）。

    - ``progress_cb(0.0~1.0)``：按 ``ffmpeg 输出时间 / 媒体时长`` 回调；时长未知时仅首尾回调。
    - ``cancel_event``（``threading.Event``）：触发后 terminate→kill 并抛 ``TranscribeError``。
    - ``duration``：调用方已探测的媒体时长（秒）；为 None 时内部降级预检一次，失败按未知时长处理。
    - ``register_proc``：可选回调，Popen 启动后回调一次、退出时回调 ``None``（供 store 登记子进程，
      配合 V2 §15 的退出强杀，防止 worker 挂起时残留 ffmpeg）。

    安全性：启动 daemon 线程持续排空 stderr（仅保留尾部 ~200 字符用于错误诊断），
    彻底避免 ffmpeg 大量错误输出写满 64KB 管道缓冲导致读取端死锁；整体超时
    ``max(120, duration*3+120)`` 秒（时长未知固定 600 秒），超时 terminate→kill 并抛错。
    """
    ffmpeg = find_media_tool("ffmpeg")
    if not ffmpeg:
        raise ExtractorNotReadyError("未找到 ffmpeg 可执行文件，请安装或放置到 third_party/bin")

    if duration is None:
        try:
            duration = probe_media(input_path).get("duration")
        except Exception:
            # 预检失败不阻断提取（最终以 ffmpeg 返回码为准），仅影响进度百分比
            duration = None

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-progress", "pipe:1", "-nostats",
        "-i", input_path,
        "-map", "0:a:0", "-vn",
        "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        output_path,
    ]

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_win_flags())
    except FileNotFoundError as e:
        raise ExtractorNotReadyError(f"ffmpeg 无法执行: {e}") from e

    # daemon 线程持续排空 stderr，避免管道缓冲写满死锁；仅保留尾部 ~200 字符用于诊断
    stderr_tail = ""
    stderr_buf = bytearray()

    def _drain_stderr() -> None:
        nonlocal stderr_tail
        try:
            for line in iter(proc.stderr.readline, b""):
                if not line:
                    break
                stderr_buf.extend(line)
                if len(stderr_buf) > 4096:  # 只保留最近 4KB，防止无限增长
                    del stderr_buf[:-4096]
        except Exception:
            pass
        try:
            stderr_tail = bytes(stderr_buf[-200:]).decode("utf-8", errors="replace").strip()
        except Exception:
            stderr_tail = ""

    stderr_thread = threading.Thread(
        target=_drain_stderr, name="ffmpeg-stderr-drain", daemon=True
    )
    stderr_thread.start()

    if register_proc is not None:
        try:
            register_proc(proc)
        except Exception:
            pass

    # 整体超时：时长已知 max(120, duration*3+120) 秒，未知固定 600 秒
    timeout = max(120, int(duration * 3 + 120)) if duration else 600
    deadline = time.monotonic() + timeout
    cancelled = False
    timed_out = False
    # 同一进度块内 ffmpeg 会同时输出 out_time_us 与 out_time_ms（同值、均为微秒），
    # 用 seen_keys 记录已见字段：见过 out_time_us 后忽略 out_time_ms，避免重复回调
    seen_keys: set[str] = set()
    try:
        for line in iter(proc.stdout.readline, b""):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _terminate(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _terminate(proc)
                break
            _handle_progress_line(line, duration, progress_cb, seen_keys)
        if not cancelled and not timed_out:
            # stdout EOF 后等待退出；剩余时间不足时同样按超时终止
            try:
                proc.wait(timeout=max(5.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate(proc)
    except Exception:
        _terminate(proc)
        raise
    finally:
        if proc.poll() is None:
            _terminate(proc)
        if register_proc is not None:
            try:
                register_proc(None)
            except Exception:
                pass
        stderr_thread.join(timeout=2.0)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass

    if cancelled:
        raise TranscribeError("任务已取消", code="cancelled")
    if timed_out:
        raise TranscribeError(
            f"音频提取超时（超过 {int(timeout)} 秒未完成），已终止 ffmpeg",
            code="extract_timeout",
        )
    if proc.returncode != 0:
        raise TranscribeError(f"音频提取失败: {_sanitize_error_text(stderr_tail, input_path)}")
    if progress_cb is not None:
        progress_cb(1.0)

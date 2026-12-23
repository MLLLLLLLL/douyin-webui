# coding: utf-8
"""音频转写 —— 任务编排：提取 -> 转写 -> 导出 -> 完成。


- 每阶段检查 ``cancel_event``；ASR 异常写入 ``failed``，不生成"成功空文稿"；
- 转写进度按 ``segment.end / audio_duration`` 计算，并遵守 §14 阶段映射；
- 提取前做磁盘预算，避免写满磁盘。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from . import exporters, records
from .engine_factory import resolve_engine
from .limits import CLOUD_ENGINES, ensure_within_cloud_duration_limit
from .media_tools import (
    _sanitize_error_text,
    estimate_wav_bytes,
    extract_audio,
    probe_media,
    wav_duration_from_bytes,
)
from .models import (
    TaskStatus,
    TranscriptRecord,
    TranscribeTask,
    TranscribeError,
    is_terminal,
    safe_task_dir,
    InvalidStateTransitionError,
    InsufficientStorageError,
)

# 总进度阶段映射（V2 §14）
_STAGE_EXTRACT_MAX = 0.25
_STAGE_TRANSCRIBE_MAX = 0.90


def _now_human() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _task_work_dir(store, task_id: str) -> Path:
    """任务工作目录：由 store.root 派生，保证与 store/records/exporters 一致。

    经 ``safe_task_dir`` 校验 task_id（防目录穿越），非法 ID 抛 ``TranscribeError``。
    """
    return safe_task_dir(store.root, task_id)


def _cleanup_intermediates(task_work_dir: Path, keep_audio: bool = False) -> None:
    """清理任务目录下的中间产物（audio.wav / segments/ / records.jsonl），失败静默。

    ``keep_audio=True``（retain_audio 保留音频）时保留 audio.wav（V2 §6.4）。
    """
    if not keep_audio:
        try:
            (task_work_dir / "audio.wav").unlink()
        except OSError:
            pass
    try:
        (task_work_dir / "records.jsonl").unlink()
    except OSError:
        pass
    segments = task_work_dir / "segments"
    if segments.exists():
        try:
            shutil.rmtree(segments)
        except OSError:
            pass


# 一次运行产出的转写记录与导出文稿（文件名与 records.py / exporters.write_all_exports 一致）；
# 重跑同一 task_id 前必须清空
_RUN_OUTPUT_FILES = (
    "records.jsonl",
    "transcript.md",
    "transcript.csv",
    "transcript.srt",
    "transcript.txt",
)


def _reset_run_outputs(task_work_dir: Path) -> None:
    """删除上一轮运行遗留的 ``records.jsonl`` 与 ``transcript.*``（重跑同一 task_id 时调用）。

    ``records.append_record`` 是追加写：被 ``workflow_runner._dispatch`` 以同一 task_id
    重新入队的 interrupted 子任务若不清空，会得到 index 重复、时间轴回退、文稿翻倍的结果。
    文件不存在时静默；删除失败（如被其他进程占用的 PermissionError）向上抛出，
    让任务以 failed 收场，而不是继续产出重复文稿。
    """
    for name in _RUN_OUTPUT_FILES:
        try:
            (task_work_dir / name).unlink()
        except FileNotFoundError:
            pass


def _ensure_not_cancelled(store, task_id: str) -> Optional[TranscribeTask]:
    """每个阶段 transition 前重新读取任务最新状态。

    若已被并发 cancel 置为终态（CANCELLED 等）返回 ``None``，调用方应立即 return，
    避免在已取消任务上继续执行或写入误导性 error（V2 §5.3）。
    """
    task = store.get_task(task_id)
    if task is None or is_terminal(task.status):
        return None
    return task


def _mark_cancelled(store, task_id: str) -> None:
    """协作式取消落点：非终态任务依次流转到 ``cancelled`` 并清理中间产物（V2 §5.1）。

    清理遵守 ``retain_audio``（保留音频）设置：勾选后取消任务保留 audio.wav（V2 §6.4）。
    """
    task = store.get_task(task_id)
    if task is None or is_terminal(task.status):
        return
    try:
        if task.status != TaskStatus.CANCELLING.value:
            store.transition(task_id, TaskStatus.CANCELLING.value)
    except InvalidStateTransitionError:
        pass
    try:
        store.transition(task_id, TaskStatus.CANCELLED.value)
    except InvalidStateTransitionError:
        pass
    # 取消后不允许残留 error 字段（避免与失败语义混淆）
    if task.error is not None:
        try:
            store.update(task_id, error=None)
        except Exception:
            pass
    _cleanup_intermediates(
        _task_work_dir(store, task_id), keep_audio=bool(task.retain_audio)
    )
    # 记录文件已删除，计数必须归零，避免详情页显示"N 条语句、暂无记录"。
    try:
        store.update(task_id, records_count=0)
    except Exception:
        pass


def _is_cloud_task(task: TranscribeTask) -> bool:
    """任务是否使用云端转写引擎（同步云模型：离散进度，取消即中断无残留订单）。"""
    return task.requested_engine in CLOUD_ENGINES or task.resolved_engine in CLOUD_ENGINES


def _confidence_type(engine_name: str) -> str:
    return "avg_logprob" if engine_name == "whisper" else "unknown"


def _confidence_raw(engine_name: str, seg) -> Optional[float]:
    """保留引擎原始置信度语义；sherpa 无句级分数存 null（V2 §9.6）。"""
    if engine_name != "whisper":
        return None
    value = getattr(seg, "confidence", None)
    return None if value is None else float(value)


def _build_meta(task: TranscribeTask, engine_name: str, duration: Optional[float], count: int) -> dict:
    engine_label = (
        "sherpa-onnx（SenseVoice）"
        if engine_name == "sherpa"
        else "MiMo-V2.5-ASR（云）"
        if engine_name == "mimo_asr"
        else f"whisper（faster-whisper {task.whisper_model or ''}）".strip()
    )
    return {
        "display_name": (task.source.get("display_name") if isinstance(task.source, dict) else None) or "未知",
        "duration_sec": duration,
        "extractor": "本地 ffmpeg（16kHz/16bit/mono）",
        "engine": engine_label,
        "transcribed_at": _now_human(),
        "records_count": count,
    }


def run_task(task_id: str, cancel_event: threading.Event, store) -> None:
    """执行一个离线转写任务，直至终态。"""
    task = store.get_task(task_id)
    if task is None or is_terminal(task.status):
        return
    if cancel_event.is_set():
        _mark_cancelled(store, task_id)
        return

    media_path = task.resolved_path
    duration = task.media_duration_sec
    # 云任务判定在 run_task 开头统一计算，异常分支与 extract_only 分支共用
    is_cloud = _is_cloud_task(task)

    try:
        # ── 阶段 1：提取 ────────────────────────────────────
        # 阶段流转前重新读取状态：已被并发 cancel 置为终态则立即退出（V2 §5.3）
        if _ensure_not_cancelled(store, task_id) is None:
            return
        store.transition(task_id, TaskStatus.EXTRACTING.value)
        store.update(task_id, progress=0.0, stage_progress=0.0)

        d = _task_work_dir(store, task_id)
        d.mkdir(parents=True, exist_ok=True)
        # 重跑（workflow_runner 复用 interrupted 子任务的同一 task_id）前清空上一轮产物，
        # 否则 records.jsonl 追加写会导致 index 重复、时间轴回退、文稿翻倍
        _reset_run_outputs(d)

        # 磁盘预算（V2 §8.4）：剩余空间 >= 估算 WAV 的 1.5 倍；
        # 时长未知时按源文件大小估算最坏情况，且不小于 1GB 固定门槛
        free = shutil.disk_usage(str(d)).free
        if duration:
            required = estimate_wav_bytes(duration) * 1.5
        else:
            # 假设整个源文件按 16kHz/16bit 单声道音频估算（最坏情况），下限 1GB
            est_duration = (task.media_size_bytes or 0) / 32000.0
            required = max(1 * 1024 ** 3, estimate_wav_bytes(est_duration) * 1.5)
        if free < required:
            raise InsufficientStorageError("磁盘空间不足，无法完成音频提取")

        audio_path = d / "audio.wav"

        def _extract_progress(ratio: float) -> None:
            stage = min(ratio, 1.0) * _STAGE_EXTRACT_MAX
            store.update(task_id, stage_progress=min(ratio, 1.0), progress=stage)

        # duration 为任务创建时已探测的结果，避免 extract_audio 内重复 probe（media_tools）
        # register_proc 供 store 登记 ffmpeg 子进程，配合 stop() 强杀（V2 §15）
        extract_audio(
            media_path,
            str(audio_path),
            progress_cb=_extract_progress,
            cancel_event=cancel_event,
            duration=duration,
            register_proc=store.register_popen,
        )

        if cancel_event.is_set():
            _mark_cancelled(store, task_id)
            return

        audio_size = os.path.getsize(audio_path) if audio_path.exists() else None
        store.update(task_id, audio_size_bytes=audio_size)

        # 提取产物固定 16kHz/16bit/mono PCM：按字节数即可精确反推真实时长（不再起 ffprobe）
        wav_duration = wav_duration_from_bytes(audio_size)

        # 媒体时长未知时用提取结果补充：优先 ffprobe，失败则退回 WAV 字节数反推
        if duration is None:
            try:
                duration = probe_media(str(audio_path)).get("duration")
            except Exception:
                duration = None
            if not duration:
                duration = wav_duration
            if duration:
                store.update(task_id, media_duration_sec=duration)

        # ── 仅分离音频：提取产物即交付物，直接完成（保留 WAV，不识别不导出）──
        # 状态机不允许 EXTRACTING 直接到 DONE，依次走过合法状态链
        if task.action == "extract_only":
            if _ensure_not_cancelled(store, task_id) is None:
                return
            store.transition(task_id, TaskStatus.TRANSCRIBING.value)
            if _ensure_not_cancelled(store, task_id) is None:
                return
            store.transition(task_id, TaskStatus.EXPORTING.value)
            store.update(task_id, progress=_STAGE_TRANSCRIBE_MAX, stage_progress=0.0)
            if _ensure_not_cancelled(store, task_id) is None:
                return
            store.update(
                task_id,
                records_count=0,
                exports=[],
                progress=1.0,
                stage_progress=1.0,
            )
            store.transition(task_id, TaskStatus.DONE.value)
            return

        # ── 阶段 2：转写 ────────────────────────────────────
        if _ensure_not_cancelled(store, task_id) is None:
            return
        # 云端成本上限二次校验（V2 §15）：创建期 ffprobe 拿不到时长时 API 层第一次校验被跳过，
        # 这里以真实 WAV 时长兜底；超限抛 MediaTooLongError → failed，不解析引擎、不上传音频
        if is_cloud:
            ensure_within_cloud_duration_limit(
                task.requested_engine,
                wav_duration if wav_duration is not None else duration,
            )
        store.transition(task_id, TaskStatus.TRANSCRIBING.value)
        store.update(task_id, progress=_STAGE_EXTRACT_MAX, stage_progress=0.0)

        if task.api_profile_id or task.api_model_id:
            engine_name, engine = resolve_engine(
                task.requested_engine,
                task.whisper_model,
                task.api_profile_id,
                task.api_model_id,
            )
        else:
            # 保留旧测试/插件对双参数 resolve_engine 的兼容。
            engine_name, engine = resolve_engine(task.requested_engine, task.whisper_model)
        store.update(task_id, resolved_engine=engine_name)

        def _cloud_progress(stage: str, ratio: float) -> None:
            # 云端离散阶段进度（V2 §14）：上传/排队/处理中/解析，不伪造精确百分比
            store.update(task_id, stage_progress=ratio, progress=ratio)

        index = 0
        try:
            if is_cloud:
                seg_iter = engine.transcribe_file(
                    str(audio_path),
                    high_precision=True,
                    cancel_event=cancel_event,
                    progress_cb=_cloud_progress,
                    context_text=task.context_text if task.context_enhance else "",
                )
            else:
                seg_iter = engine.transcribe_file(
                    str(audio_path),
                    high_precision=True,
                    cancel_event=cancel_event,
                )
            for seg in seg_iter:
                if cancel_event.is_set():
                    _mark_cancelled(store, task_id)
                    return
                index += 1
                rec = TranscriptRecord(
                    index=index,
                    start_sec=float(seg.start),
                    end_sec=float(seg.end),
                    text=seg.text,
                    engine=engine_name,
                    confidence_raw=_confidence_raw(engine_name, seg),
                    confidence_type=_confidence_type(engine_name),
                )
                records.append_record(task_id, rec, root=store.root)
                if duration and duration > 0:
                    ratio = min(1.0, float(seg.end) / duration)
                    stage = _STAGE_EXTRACT_MAX + ratio * (_STAGE_TRANSCRIBE_MAX - _STAGE_EXTRACT_MAX)
                    store.update(task_id, stage_progress=ratio, progress=stage, records_count=index)
                else:
                    store.update(task_id, records_count=index)
        finally:
            close = getattr(engine, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass

        if cancel_event.is_set():
            _mark_cancelled(store, task_id)
            return

        # ── 阶段 3：导出 ────────────────────────────────────
        if _ensure_not_cancelled(store, task_id) is None:
            return
        store.transition(task_id, TaskStatus.EXPORTING.value)
        store.update(task_id, progress=_STAGE_TRANSCRIBE_MAX, stage_progress=0.0)

        all_records = list(records.iter_records(task_id, root=store.root))
        meta = _build_meta(task, engine_name, duration, len(all_records))
        export_files = exporters.write_all_exports(task_id, all_records, meta, root=store.root)

        if cancel_event.is_set():
            _mark_cancelled(store, task_id)
            return

        # 默认不保留音频（V2 §6.4）
        if not task.retain_audio and audio_path.exists():
            try:
                audio_path.unlink()
            except OSError:
                pass

        store.update(
            task_id,
            exports=export_files,
            records_count=len(all_records),
            progress=1.0,
            stage_progress=1.0,
        )
        store.transition(task_id, TaskStatus.DONE.value)

    except Exception as e:
        if cancel_event.is_set():
            _mark_cancelled(store, task_id)
            return
        # 已被并发 cancel 置为终态：不覆盖为 failed，避免误导性错误（V2 §5.3）
        latest = store.get_task(task_id)
        if latest is None or is_terminal(latest.status):
            return
        code = getattr(e, "code", None) or "transcribe_error"
        message = str(e) or type(e).__name__
        # 非 TranscribeError 的引擎/IO 异常（sherpa/soundfile 等）可能携带本地绝对路径，
        # 落 error 前统一脱敏，避免经任务详情 API 回显内部路径（V2 §15）
        if not isinstance(e, TranscribeError):
            message = _sanitize_error_text(message, task.resolved_path)
        try:
            store.set_error(task_id, code, message)
        except Exception:
            pass
        try:
            store.transition(task_id, TaskStatus.FAILED.value)
        except (InvalidStateTransitionError, KeyError):
            pass
        # 失败路径清理中间产物（V2 §6.4：默认不保留 audio.wav）
        _cleanup_intermediates(_task_work_dir(store, task_id), keep_audio=latest.retain_audio)
        try:
            store.update(task_id, records_count=0)
        except Exception:
            pass

# coding=utf-8
"""直播监控的生命周期。

创建/停止/收尾监控、状态持久化、启动清理与日志导出。状态经
``monitor_registry``；执行体 ``DouyinLive`` 留在 ``server``，此处在函数内延迟导入，
避免两个模块在加载期互相依赖。
"""

from __future__ import annotations

import datetime
import json
import re
import sys
import threading
import time
import uuid
from pathlib import Path

from loguru import logger

from services.asr import ASRConfig

from dy_live import monitor_registry as registry
from dy_live.log_format import (
    PRODUCT_EVENT_FIELDS,
    log_cursor as _log_cursor,
    normalize_log_record,
    record_key as _record_key,
    split_log_message as _split_log_message,
)
from dy_live.log_store import _read_historical_logs
from dy_live.session_meta import update_session_meta as _update_session_meta
from dy_live.session_meta import write_session_manifest as _write_session_manifest
from utils.app_paths import get_runtime_root as _get_runtime_root


# 状态文件写入失败感知：连续失败计数与「写失败」标记，供 list API 与日志告警。
_monitors_save_failures = 0
_monitors_save_failed = False


def _server():
    """延迟导入执行体与日志导出。

    ``DouyinLive`` 与导出函数定义在 ``server``，而 ``server`` 又在模块级导入本模块，
    故只能在调用点导入以避免加载期循环。
    """
    from dy_live import server as _s
    return _s

def _retain_finalizing_work(monitor_id: str) -> dict | None:
    with registry.lock:
        job = registry.finalizing_jobs.get(monitor_id)
        if job is not None:
            job["pending"] += 1
        return job


def _release_finalizing_work(job: dict | None) -> None:
    if job is None:
        return
    with registry.lock:
        job["pending"] -= 1
        if job["pending"] == 0:
            if registry.finalizing_jobs.get(job["id"]) is job:
                registry.finalizing_jobs.pop(job["id"])
            job["done"].set()


def _finalize_monitor(monitor_id: str, reason: str = "unknown") -> None:
    """统一收敛监控退出路径:停写 → flush → 导出 → 移除 → 触发最终转写 → 写状态。

    幂等:重复调用时 monitor 已不在 ``registry.monitors`` 中,直接返回(不重复导出/转写)。
    停止痕迹(P0-4):最终 status/stopped_at 写入 ``registry.finalized_states`` 并随状态文件持久化。
    P1-3:先停写(WS 关闭,on_message 不再产生新写入)再 flush 句柄,
    保证导出的 CSV/JSONL 与最终落盘一致(无缺尾/半行)。
    """
    with registry.lock:
        info = registry.monitors.get(monitor_id)
        if info is None or info.get("_finalizer_claimed"):
            return
        # Register before any blocking IO or removal from the active map.
        info["_finalizer_claimed"] = True
        job = {"id": monitor_id, "live_obj": info["live_obj"],
               "live_id": info.get("live_id", ""), "watch_id": info.get("watch_id", ""),
               "pending": 1, "done": threading.Event()}
        registry.finalizing_jobs[monitor_id] = job
    try:
        _finalize_claimed_monitor(monitor_id, reason, info)
    finally:
        live = info["live_obj"]
        if getattr(live, "watch_id", ""):
            workers = [worker for worker in (getattr(live, "_chat_thread", None), info.get("thread"))
                       if worker is not None and worker is not threading.current_thread() and worker.is_alive()]
            if workers:
                retained = _retain_finalizing_work(monitor_id)
                def wait_session_workers() -> None:
                    try:
                        for worker in workers:
                            worker.join()
                    finally:
                        _release_finalizing_work(retained)
                threading.Thread(target=wait_session_workers,
                                 name=f"session-close-{monitor_id}", daemon=True).start()
        _release_finalizing_work(job)


def _finalize_claimed_monitor(monitor_id: str, reason: str, info: dict) -> None:
    live_obj = info["live_obj"]
    log_path = info.get("log_path")
    if getattr(live_obj, "watch_id", ""):
        # Wake the owner before draining so it cannot resume audio mid-finalize.
        try:
            live_obj.stop()
        except Exception as exc:
            logger.error(f"[monitor] watch stop failed during finalize({monitor_id}): {exc}")
    # Stop audio production and drain ASR while its log callbacks are accepted.
    if getattr(live_obj, "enable_transcribe", False):
        try:
            live_obj._drain_transcription()
        except Exception as exc:
            live_obj._asr_diag["drained"] = False
            live_obj._transcribe_status = "error"
            logger.error(f"[ASR] drain failed: {exc}")
        if live_obj._asr_diag.get("drained") is False and live_obj._cloud_audio_is_temporary():
            with registry.lock:
                info["_accept_transcript"] = True
                registry.draining[monitor_id] = info
    _server()._seal_monitor_writes(info)
    # P1-3 步骤 1:先停写(WS 关闭),on_message 不再产生新写入
    try:
        live_obj.stop()
    except Exception as exc:
        # A closed/broken websocket must not strand the monitor in running
        # state. Continue with the durable log and final state cleanup.
        logger.error(f"[monitor] stop failed during finalize({monitor_id}): {exc}")
    # P1-3 步骤 2:flush 缓存句柄,确保导出读到完整落盘数据
    if log_path:
        _server()._flush_log_handle(Path(log_path))
    # P1-3 步骤 3:导出(此时 monitor 仍在 registry.monitors 中,可解析 log_path)
    export_path = None
    try:
        export_path = _server().export_monitor_logs(monitor_id)
    except Exception as exc:
        # 导出失败不阻止移除/停止:监控仍须被清理,导出留给人工或下次尝试
        logger.error(f"[monitor] finalize 导出失败({monitor_id}): {exc}")
    with registry.lock:
        info = registry.monitors.pop(monitor_id, None)
        if info is not None:
            final_status = "error" if (reason.startswith("run_exception") or reason in ("room_info_error", "detail_fetch_exhausted", "reconnect_exhausted", "pipeline_start_failed")) else "stopped"
            # —— 操作日志：监听结束收尾（audit_key 幂等，失败静默） ——
            if info.get("op_id"):
                try:
                    from services.history_db import HistoryDatabase
                    duration_ms = int((time.time() - float(info.get("started_at") or time.time())) * 1000)
                    HistoryDatabase().finish_operation(
                        info["op_id"],
                        "failed" if final_status == "error" else "success",
                        total_fetched=0,
                        total_new=0,
                        duration_ms=duration_ms,
                        error_message=reason if final_status == "error" else None,
                    )
                except Exception:
                    pass
            final_state = {
                "id": monitor_id,
                "watch_id": info.get("watch_id", ""),
                "previous_monitor_id": info.get("previous_monitor_id", ""),
                "restart_interrupted": info.get("restart_interrupted", False),
                "chat_status": getattr(live_obj, "_chat_status", "stopped"),
                "room_url": info.get("room_url", ""),
                "enable_chat": info.get("enable_chat", True),
                "enable_gift": info.get("enable_gift", False),
                "enable_viewer": info.get("enable_viewer", False),
                "enable_product": info.get("enable_product", False),
                "enable_record": info.get("enable_record", False),
                "output_dir": info.get("output_dir", ""),
                "session_dir": info.get("session_dir", ""),
                "record_file": info.get("record_file", ""),
                "started_at": info.get("started_at", time.time()),
                "heartbeat": info.get("heartbeat", time.time()),
                "status": final_status,
                "stopped_at": time.time(),
                "stop_reason": reason,
                "anchor_id": info.get("anchor_id", info.get("live_id", monitor_id)),
                "live_id": info.get("live_id", ""),
                "log_path": str(info.get("log_path")) if info.get("log_path") else "",
                "session_meta": dict(info.get("session_meta") or {}),
                "export_path": str(export_path) if export_path else "",
                "transcribe_status": getattr(live_obj, "_transcribe_status", "idle"),
                "audio_dir": getattr(live_obj, "_audio_dir", ""),
                "asr_mode": getattr(live_obj, "_asr_mode", "disabled"),
                "asr_diag": (
                    dict(getattr(live_obj, "_asr_diag", {}) or {})
                    if isinstance(getattr(live_obj, "_asr_diag", {}), dict) else {}
                ),
                "transcript_files": (
                    list(getattr(live_obj, "_transcript_files", []) or [])
                    if isinstance(getattr(live_obj, "_transcript_files", []), (list, tuple)) else []
                ),
            }
            registry.finalized_states[monitor_id] = final_state
            # 容量上限:防止长期运行 registry.finalized_states 无界增长
            while len(registry.finalized_states) > registry.FINALIZED_STATES_MAX:
                oldest = next(iter(registry.finalized_states))
                del registry.finalized_states[oldest]
    if info is None:
        return
    _write_session_manifest(info, live_obj, final_state, export_path)
    # ASR 管线先停止(避免关句柄后语音线程仍向已关闭句柄写)
    if hasattr(live_obj, "enable_transcribe") and live_obj.enable_transcribe:
        live_obj._audio_stop_event.set()
        job = _retain_finalizing_work(monitor_id)
        def run_final() -> None:
            try:
                live_obj._run_final_transcribe(monitor_id, info.get("log_path"))
            finally:
                _release_finalizing_work(job)
        live_obj._final_thread = threading.Thread(
            target=run_final,
            daemon=True,
        )
        try:
            live_obj._final_thread.start()
        except Exception:
            _release_finalizing_work(job)
            raise
        logger.info(f"[ASR] {reason} 触发精转: {monitor_id}")
    try:
        # P1-1:P1-3 步骤 4:finalize 时统一 flush+close 日志句柄,释放资源
        if log_path:
            _server()._close_log_handle(Path(log_path))
            # 竞态兜底:close 后若 on_message 恰好重开了句柄,这里再关一次(幂等)
            _server()._close_log_handle(Path(log_path))
    finally:
        # post-pop 清理异常不得跳过最终状态保存,否则状态文件残留「running」僵尸记录
        print(f"[monitor] finalized {monitor_id} (reason={reason}); exported logs to {export_path}")
        _save_monitors()


def _auto_stop_monitor(monitor_id: str) -> None:
    """Export then remove a monitor after the platform reports its live ended."""
    _finalize_monitor(monitor_id, reason="offline")


def _save_monitors() -> None:
    """持久化当前监控配置到 JSON 文件。

    P2-1 完整版:写失败不静默 —— 记录 error 日志 + 连续失败计数 + 即时重试一次
    (瞬时 IO 错误可自愈);重试仍失败则置 ``_monitors_save_failed`` 标记,
    服务以降级内存态继续运行(list API / 日志可查),下次心跳周期再试。
    """
    global _monitors_save_failures, _monitors_save_failed

    def _do_save() -> None:
        # 快照构建与 tmp 写 + replace 必须在同一把锁内:
        # 否则心跳线程(快照于 finalize 前、提交于 finalize 后)会复活陈旧 running 记录并覆盖停止痕迹
        with registry.save_lock:
            registry.state_path.parent.mkdir(parents=True, exist_ok=True)
            with registry.lock:
                configs = []
                now = time.time()
                for mid, info in registry.monitors.items():
                    configs.append({
                        "id": mid,
                        "watch_id": info.get("watch_id", ""),
                        "previous_monitor_id": info.get("previous_monitor_id", ""),
                        "restart_interrupted": info.get("restart_interrupted", False),
                        "live_id": info.get("live_id", ""),
                        "audio_dir": getattr(info.get("live_obj"), "_audio_dir", ""),
                        "asr_mode": getattr(info.get("live_obj"), "_asr_mode", "disabled"),
                        "room_url": info["room_url"],
                        "enable_chat": info.get("enable_chat", True),
                        "enable_gift": info.get("enable_gift", False),
                        "enable_viewer": info.get("enable_viewer", False),
                        "enable_product": info.get("enable_product", False),
                        "enable_record": info.get("enable_record", False),
                        "privacy_mask": info.get("privacy_mask", False),
                        "output_dir": info.get("output_dir", ""),
                        "session_dir": info.get("session_dir", ""),
                        "record_file": info.get("record_file", ""),
                        "started_at": info.get("started_at", now),
                        "heartbeat": info.get("heartbeat", now),
                        "status": info.get("status", "running"),
                        "stopped_at": info.get("stopped_at"),
                    })
                # 已停止监控的最终状态(P0-4:停止落痕迹,保留至下次启动清理;容量受限)
                for mid, final in list(registry.finalized_states.items())[-registry.FINALIZED_STATES_MAX:]:
                    configs.append(dict(final))
                by_id = {config["id"]: config for config in configs}
                for mid, recovery in registry.pending_audio_cleanup.items():
                    if mid in by_id:
                        by_id[mid].update({key: value for key, value in recovery.items() if key != "status"})
                    else:
                        config = {**recovery, "transcript_files": list(registry.completed_transcript_files.get(mid, []))}
                        configs.append(config)
                        by_id[mid] = config
                indexed = {config["id"] for config in configs}
                for mid, files in registry.completed_transcript_files.items():
                    if mid not in indexed:
                        configs.append({"id": mid, "status": "completed", "transcript_files": list(files)})
            tmp = registry.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(configs, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(registry.state_path)

    try:
        _do_save()
        _monitors_save_failures = 0
        _monitors_save_failed = False
    except Exception as exc:
        # P2-1 完整版:即时重试一次(瞬时 IO 错误如磁盘满释放后可自愈)
        try:
            _do_save()
            _monitors_save_failures = 0
            _monitors_save_failed = False
            logger.warning(f"[monitor] 状态文件写入瞬时失败后重试成功: {exc}")
            return
        except Exception as exc2:
            _monitors_save_failures += 1
            if _monitors_save_failures >= registry.MONITORS_SAVE_FAILURE_THRESHOLD:
                _monitors_save_failed = True
            logger.error(f"[monitor] 状态文件写入失败(第 {_monitors_save_failures} 次): {exc2}")


def _remember_cloud_audio_cleanup(monitor_id: str, output_dir: str | Path, audio_dir: str | Path = "") -> None:
    if not monitor_id:
        return
    with registry.lock:
        registry.pending_audio_cleanup[monitor_id] = {
            "id": monitor_id, "status": "cleanup_pending", "asr_mode": "cloud",
            "output_dir": str(output_dir), "audio_dir": str(audio_dir), "audio_cleanup_pending": True,
        }


def _forget_cloud_audio_cleanup(monitor_id: str, audio_dir: str | Path) -> None:
    with registry.lock:
        recovery = registry.pending_audio_cleanup.get(monitor_id)
        if recovery is not None and recovery["audio_dir"] == str(audio_dir):
            registry.pending_audio_cleanup.pop(monitor_id, None)


def _forget_recovered_audio_root(root: Path) -> None:
    """After a successful scan, drop only retries whose marked audio is gone."""
    with registry.lock:
        recoveries = list(registry.pending_audio_cleanup.items())
    for mid, recovery in recoveries:
        if recovery["output_dir"] != str(root):
            continue
        try:
            audio_dir = recovery["audio_dir"]
            if audio_dir and (Path(audio_dir) / ".cloud-audio.json").exists():
                continue
        except OSError:
            continue
        with registry.lock:
            if registry.pending_audio_cleanup.get(mid) is recovery:
                registry.pending_audio_cleanup.pop(mid, None)


def cleanup_monitors_on_startup() -> int:
    """服务启动时清理遗留监控状态。返回被清理的监控数量。"""
    _server()._cleanup_orphan_csv_exports()
    try:
        configs = (json.loads(registry.state_path.read_text(encoding="utf-8"))
                   if registry.state_path.exists() else [])
        if not isinstance(configs, list):
            raise ValueError("监听状态文件格式无效")
        # Preserve old completed recordings before the bounded monitor state
        # is pruned on first startup after installing device downloads.
        from utils.media_catalog import register_media_file
        for config in configs:
            if not isinstance(config, dict) or config.get("status") not in {"stopped", "error"} or not config.get("stopped_at"):
                continue
            mid, live_id = str(config.get("id", "")), str(config.get("live_id", ""))
            if re.fullmatch(r"[\w-]+", mid) and re.fullmatch(r"[\w-]+", live_id):
                record_root = Path(config.get("output_dir") or (_get_runtime_root() / "datas" / "Downloads" / "live"))
                candidates = []
                record_file = str(config.get("record_file") or "")
                if record_file:
                    candidates.append(Path(record_file))
                candidates.append(record_root / f"{live_id}_{mid}.flv")
                for candidate in candidates:
                    try:
                        candidate.resolve().relative_to(record_root.resolve())
                    except (OSError, ValueError):
                        continue
                    if candidate.is_file():
                        register_media_file(candidate, source="live")
                        break
        # 监听本身不跨重启恢复，但已经生成的最终文稿仍应可下载。
        # 将文件索引转入运行态后再清理旧的 monitor 状态。
        if isinstance(configs, list):
            with registry.lock:
                for config in configs:
                    if not isinstance(config, dict):
                        continue
                    monitor_id = str(config.get("id") or "")
                    files = [
                        str(path) for path in (config.get("transcript_files") or [])
                        if str(path) and Path(str(path)).is_file()
                    ]
                    if monitor_id and files:
                        registry.completed_transcript_files[monitor_id] = files
        cleanup_orphan_cloud_audio(configs)
        count = len(configs)
        # Clear stale running state by atomically saving the restored file
        # index. A failed replace leaves the original recovery data intact.
        _save_monitors()
        if count:
            print(f"[startup] Cleaned up {count} monitor(s) from previous run.", file=sys.stderr)
        return count
    except Exception as exc:
        logger.error(f"[startup] 清理遗留监控状态失败: {exc}")
        # A damaged index must not prevent recovery of marked audio in the
        # default output root. Keep the damaged index for diagnosis.
        cleanup_orphan_cloud_audio([])
        return 0


def cleanup_orphan_cloud_audio(configs: list[dict]) -> int:
    """Scan only known output roots and marked direct session/audio directories."""
    roots = {Path(_server()._resolve_record_dir())}
    with registry.lock:
        recovery_configs = list(registry.pending_audio_cleanup.values())
    for config in [*configs, *recovery_configs]:
        if not isinstance(config, dict):
            continue
        try:
            root = Path(_server()._resolve_record_dir(config.get("output_dir", "")))
            roots.add(root)
        except (ValueError, OSError):
            if config.get("asr_mode") == "cloud" or config.get("audio_cleanup_pending"):
                _remember_cloud_audio_cleanup(str(config.get("id") or ""),
                    config.get("output_dir") or "", config.get("audio_dir") or "")
            continue
        if config.get("asr_mode") == "cloud" or config.get("audio_cleanup_pending"):
            _remember_cloud_audio_cleanup(str(config.get("id") or ""), root, config.get("audio_dir") or "")
    with registry.lock:
        active = {Path(info["live_obj"]._audio_dir).resolve()
                  for info in [*registry.monitors.values(), *registry.draining.values(), *registry.finalizing_jobs.values()]
                  if getattr(info.get("live_obj"), "_audio_dir", "")}
    removed = 0
    for root in roots:
        try:
            if not root.is_dir():
                if not root.exists():
                    _forget_recovered_audio_root(root)
                continue
            if _server().is_link_or_reparse(root):
                continue
            for session in root.iterdir():
                if not session.is_dir() or _server().is_link_or_reparse(session):
                    continue
                match = re.fullmatch(r"\d+_([A-Za-z0-9-]{1,64})", session.name)
                audio = session / "audio"
                if not match or not audio.is_dir() or audio.resolve() in active:
                    continue
                if not (audio / ".cloud-audio.json").exists():
                    continue
                try:
                    removed += _server().cleanup_marked_cloud_audio(audio, match.group(1))
                    _forget_cloud_audio_cleanup(match.group(1), audio)
                except (OSError, ValueError, TypeError):
                    _remember_cloud_audio_cleanup(match.group(1), root, audio)
                    logger.warning(f"[ASR] 无法清理旧场次音频: {session.name}")
            _forget_recovered_audio_root(root)
        except OSError as exc:
            logger.warning(f"[ASR] 无法扫描音频输出目录: {exc}")
    return removed


def shutdown_monitors(timeout: float | None = None) -> None:
    """Finalize rooms concurrently and wait for their text/audio workers on exit."""
    with registry.lock:
        jobs = {id(job): job for job in registry.finalizing_jobs.values()}
        rooms = [(mid, info["live_obj"]) for mid, info in
                 {**registry.finalizing_jobs, **registry.draining, **registry.monitors}.items()]
    workers = []
    for mid, _ in rooms:
        worker = threading.Thread(target=_finalize_monitor, args=(mid, "shutdown"), daemon=True)
        workers.append(worker)
        worker.start()
    cfg = ASRConfig.from_env()
    deadline = time.monotonic() + (timeout if timeout is not None else
                                 cfg.cloud_shutdown_budget + cfg.cloud_request_budget + 30)
    for worker in workers:
        worker.join(max(0, deadline - time.monotonic()))
    with registry.lock:
        jobs.update({id(job): job for job in registry.finalizing_jobs.values()})
    for job in jobs.values():
        job["done"].wait(max(0, deadline - time.monotonic()))
    for _, live in rooms:
        # Finalization can create the deferred cleanup thread while we wait.
        # Resolve each worker after joining the previous one.
        for attribute in ("_chat_thread", "_audio_thread", "_pipeline", "_final_thread", "_cleanup_thread"):
            worker = getattr(live, attribute, None)
            if worker is not None and worker is not threading.current_thread():
                worker.join(max(0, deadline - time.monotonic()))
    _save_monitors()


def _generate_monitor_id() -> str:
    """P2-2:生成 8 位短 id,对现存 monitor/已停止痕迹查重,冲突则重新生成。

    同时检查磁盘上是否已存在同 id 的历史日志/归档段(review I2):
    避免新监控继承上一次进程运行的旧归档,造成陈旧记录泄漏进导出/transcript。
    """

    def _in_use(mid: str) -> bool:
        if mid in registry.monitors or mid in registry.finalized_states or mid in registry.finalizing_jobs or mid in registry.pending_audio_cleanup:
            return True
        # 磁盘查重:live_*_{mid}.jsonl 或归档段存在即视为占用
        try:
            if registry.logs_dir.is_dir():
                for p in registry.logs_dir.glob(f"live_*_{mid}.jsonl*"):
                    if p.is_file():
                        return True
        except OSError:
            pass
        return False

    monitor_id = str(uuid.uuid4())[:8]
    while _in_use(monitor_id):
        monitor_id = str(uuid.uuid4())[:8]
    return monitor_id


def add_monitor(room_url: str, enable_chat: bool = True, enable_gift: bool = False,
                 enable_viewer: bool = False, enable_product: bool = False,
                 enable_record: bool = False, output_dir: str = "",
                 enable_transcribe: bool = False, asr_engine: str = "auto",
                 api_profile_id: str = "", api_model_id: str = "",
                 speaker_mode: str = "all",
                 whisper_model: str = "", whisper_model_final: str = "",
                 sherpa_streaming: bool = False,
                 privacy_mask: bool = False, watch_id: str = "",
                 previous_monitor_id: str = "", restart_interrupted: bool = False) -> str:
    """Reserve a room atomically before creating any session resources."""
    live_id = _server().normalize_live_input(room_url)
    reservation = object()
    with registry.lock:
        # Reservations also cover the gap before a newly built thread starts.
        active = {mid: info for mid, info in registry.monitors.items()
                  if info.get("_finalizer_claimed") or info.get("status") == "starting"
                  or info["thread"].is_alive()}
        owned = {**active, **registry.draining, **registry.finalizing_jobs}
        for mid, info in owned.items():
            room = info.get("live_id") or getattr(info.get("live_obj"), "live_id", "")
            if room != live_id:
                continue
            closing = mid in registry.draining or mid in registry.finalizing_jobs or info.get("_finalizer_claimed")
            if not closing and (not watch_id or info.get("watch_id") == watch_id):
                return mid
            raise ValueError("该直播间已有任务运行或正在收尾，请等待结束后再试")
        if live_id in registry.start_reservations:
            raise ValueError("该直播间正在启动，请稍后再试")
        occupied_rooms = {info.get("live_id") or getattr(info.get("live_obj"), "live_id", "")
                          for info in owned.values()}
        pending_count = len(set(registry.start_reservations) - occupied_rooms)
        if len(owned) + pending_count >= registry.MAX_ACTIVE_MONITORS:
            raise ValueError(f"直播监听数量已达上限({registry.MAX_ACTIVE_MONITORS} 个)，请先停止部分监听后再试")
        registry.start_reservations[live_id] = reservation
    try:
        return _add_monitor_reserved(room_url, enable_chat, enable_gift, enable_viewer,
            enable_product, enable_record, output_dir, enable_transcribe, asr_engine,
            api_profile_id, api_model_id, speaker_mode, whisper_model, whisper_model_final,
            sherpa_streaming, privacy_mask, watch_id, previous_monitor_id, restart_interrupted)
    finally:
        with registry.lock:
            if registry.start_reservations.get(live_id) is reservation:
                registry.start_reservations.pop(live_id, None)


def _add_monitor_reserved(room_url: str, enable_chat: bool = True, enable_gift: bool = False,
                 enable_viewer: bool = False, enable_product: bool = False,
                 enable_record: bool = False, output_dir: str = "",
                 enable_transcribe: bool = False, asr_engine: str = "auto",
                 api_profile_id: str = "", api_model_id: str = "",
                 speaker_mode: str = "all", whisper_model: str = "", whisper_model_final: str = "",
                 sherpa_streaming: bool = False, privacy_mask: bool = False,
                 watch_id: str = "", previous_monitor_id: str = "",
                 restart_interrupted: bool = False) -> str:
    """添加直播间监控，返回 monitor_id。
    由 DouyinLive.on_message 按对应开关状态决定是否记录各类型事件。"""
    from services.collect import runtime as common_util
    from services.asr.config import WHISPER_MODELS

    live_id = _server().normalize_live_input(room_url)

    if watch_id:
        from douyin_get.core.config import load_runtime_config
        from request_builder.auth import DouyinAuth
        auth = DouyinAuth()
        auth.perepare_auth(load_runtime_config().dy_live_cookies, "", "")
    else:
        if common_util.dy_live_auth is None:
            common_util.load_env()
        auth = common_util.dy_live_auth

    # 模型名白名单校验
    if whisper_model not in WHISPER_MODELS:
        raise ValueError(f"无效的粗转模型: {whisper_model}，可选: {', '.join(m for m in WHISPER_MODELS if m)}")
    if whisper_model_final not in WHISPER_MODELS:
        raise ValueError(f"无效的精转模型: {whisper_model_final}，可选: {', '.join(m for m in WHISPER_MODELS if m)}")

    # P2-2:8 位短 id 生成后对现存 monitor 查重,冲突则重新生成(不覆盖既有条目)
    monitor_id = _generate_monitor_id()
    log_buffer: list[dict] = []
    log_path = registry.logs_dir / f"live_{live_id}_{monitor_id}.jsonl"

    def _store_record(record: dict) -> None:
        _server()._store_monitor_record(monitor_id, log_path, log_buffer, record)

    def _log_line(msg: str):
        timestamp = datetime.datetime.now().astimezone().isoformat(timespec="microseconds")
        message_action, message_content = _split_log_message(msg)
        record = {
            "timestamp": timestamp,
            "entry_id": uuid.uuid4().hex,
            "monitor_id": monitor_id,
            "room_name": live_id,
            "message_time": timestamp[11:19],
            "message_action": message_action,
            "message_content": message_content,
            "line": f"[{timestamp[11:19]}] {msg}",
        }
        _store_record(record)

    def _log_event(msg: str, event: dict) -> None:
        timestamp = datetime.datetime.now().astimezone().isoformat(timespec="microseconds")
        action = str(event.get("message_action") or "系统")
        content = str(event.get("message_content") or "")
        record = {
            "timestamp": timestamp,
            "entry_id": uuid.uuid4().hex,
            "monitor_id": monitor_id,
            "room_name": live_id,
            "message_time": timestamp[11:19],
            "message_action": action,
            "message_content": content,
            "line": f"[{timestamp[11:19]}] {msg}",
        }
        record.update({
            key: str(event.get(key) or "")
            for key in ("viewer_nickname", "viewer_user_id", "viewer_display_id", "viewer_sec_uid")
        })
        record.update({
            key: str(event.get(key) or "")
            for key in PRODUCT_EVENT_FIELDS
            if key in event
        })
        _store_record(record)

    def _update_room_info(room_info: dict) -> None:
        _update_session_meta(monitor_id, room_info)

    live = _server().DouyinLive(
        live_id,
        auth,
        log_callback=_log_line,
        event_callback=_log_event,
        room_info_callback=_update_room_info,
        offline_callback=lambda: _auto_stop_monitor(monitor_id),
        enable_chat=enable_chat,
        enable_gift=enable_gift,
        enable_viewer=enable_viewer,
        enable_product=enable_product,
        enable_record=enable_record,
        enable_transcribe=enable_transcribe,
        asr_engine=asr_engine,
        api_profile_id=api_profile_id,
        api_model_id=api_model_id,
        speaker_mode=speaker_mode,
        whisper_model=whisper_model,
        whisper_model_final=whisper_model_final,
        sherpa_streaming=sherpa_streaming,
        record_dir=output_dir,
        monitor_id=monitor_id,
        privacy_mask=privacy_mask,
        watch_id=watch_id,
    )

    def _run():
        try:
            if watch_id:
                live.start_watch_session()
            else:
                live.start_ws()
        except Exception as e:
            # 截断异常文本:完整异常(可能含 URL/cookie 片段)不得写入 JSONL 日志与状态文件
            safe_detail = (str(e)[:200] or type(e).__name__)
            _log_line(f"监控异常: {safe_detail}")
            _finalize_monitor(monitor_id, reason=f"run_exception:{safe_detail}")

    thread = threading.Thread(target=_run, name=f"live-{monitor_id}", daemon=True)

    # —— 操作日志：监听开始即建档（与采集/转写同一份历史档案） ——
    # audit_key=live:<monitor_id> 幂等；写入失败不阻断监听
    op_id = None
    try:
        from services.history_db import HistoryDatabase
        op_id = HistoryDatabase().create_operation(
            "live", "live", room_url[:500],
            extra={"monitor_id": monitor_id, "live_id": live_id, "watch_id": watch_id,
                   "previous_monitor_id": previous_monitor_id, "restart_interrupted": restart_interrupted},
            audit_key=f"live:{monitor_id}",
        )
    except Exception:
        op_id = None

    with registry.lock:
        registry.monitors[monitor_id] = {
            "id": monitor_id,
            "watch_id": watch_id,
            "previous_monitor_id": previous_monitor_id,
            "restart_interrupted": restart_interrupted,
            "op_id": op_id,
            "room_url": room_url,
            "live_id": live_id,
            "live_obj": live,
            "thread": thread,
            "log_buffer": log_buffer,
            "log_path": log_path,
            "anchor_id": live_id,
            "session_meta": {},
            "enable_chat": enable_chat,
            "enable_gift": enable_gift,
            "enable_viewer": enable_viewer,
            "enable_product": enable_product,
            "enable_record": enable_record,
            "enable_transcribe": enable_transcribe,
            "asr_engine": asr_engine,
            "api_profile_id": api_profile_id,
            "api_model_id": api_model_id,
            "privacy_mask": privacy_mask,
            "speaker_mode": speaker_mode,
            "whisper_model": whisper_model,
            "whisper_model_final": whisper_model_final,
            "sherpa_streaming": sherpa_streaming,
            "output_dir": output_dir,
            "session_dir": live._session_dir() if hasattr(live, "_session_dir") else "",
            "record_file": live._record_path() if hasattr(live, "_record_path") else "",
            "started_at": time.time(),
            "heartbeat": time.time(),
            "status": "starting",
        }

    if watch_id:
        _update_session_meta(monitor_id, {})
    try:
        thread.start()
    except Exception:
        _finalize_monitor(monitor_id, reason="thread_start_failed")
        raise
    with registry.lock:
        info = registry.monitors.get(monitor_id)
        if info is not None:
            info["status"] = "running"
    print(f"[monitor] added {monitor_id} for room {live_id}")
    _save_monitors()
    return monitor_id


def monitor_session_state(monitor_id: str) -> dict | None:
    """Return lifecycle state, including resources retained after the active pop."""
    with registry.lock:
        info = (registry.monitors.get(monitor_id) or registry.draining.get(monitor_id)
                or registry.finalizing_jobs.get(monitor_id) or registry.finalized_states.get(monitor_id))
        if info is None:
            return None
        live = info.get("live_obj")
        closing = (monitor_id in registry.finalizing_jobs or monitor_id in registry.draining
                   or info.get("_finalizer_claimed"))
        active = monitor_id in registry.monitors
        status = ("closing" if closing else "starting" if active and getattr(live, "_session_starting", False)
                  else "running" if active else "stopped")
        return {"id": monitor_id, "status": status,
                "live_id": info.get("live_id") or getattr(live, "live_id", ""),
                "watch_id": info.get("watch_id") or getattr(live, "watch_id", ""),
                "chat_status": getattr(live, "_chat_status", info.get("chat_status", "stopped")),
                "transcribe_status": getattr(live, "_transcribe_status", info.get("transcribe_status", "idle")),
                "asr_diag": live._asr_snapshot() if live is not None else dict(info.get("asr_diag") or {})}


def stop_monitor_session(monitor_id: str, reason: str = "offline") -> None:
    _finalize_monitor(monitor_id, reason=reason)


def list_monitors() -> list[dict]:
    """返回当前所有活跃监控的摘要列表。"""
    result: list[dict] = []
    with registry.lock:
        for mid, info in list(registry.monitors.items()):
            live = info["live_obj"]
            is_alive = info["thread"].is_alive()
            heartbeat = info.get("heartbeat", info.get("started_at", 0)) or 0
            # 失联阈值 = 3×心跳周期(与 viewer_interval 解耦,非硬编码 90s)
            heartbeat_stale_seconds = 3 * getattr(live, "viewer_interval", 30)
            uptime_sec = int(time.time() - info["started_at"])
            hours, remainder = divmod(uptime_sec, 3600)
            minutes, seconds = divmod(remainder, 60)
            uptime_str = f"{hours}时{minutes}分{seconds}秒" if hours else f"{minutes}分{seconds}秒"
            if is_alive and time.time() - heartbeat > heartbeat_stale_seconds:
                status = "lost"
            else:
                status = "running" if is_alive else "stopped"
            product_lock = getattr(live, "_product_lock", None)
            if product_lock is None:
                product_status = "disabled"
                product_error = ""
                product_last_at = ""
                product_latest = {}
                product_success_count = 0
                product_failure_count = 0
            else:
                with product_lock:
                    product_status = getattr(live, "_product_status", "waiting")
                    product_error = getattr(live, "_product_last_error", "")
                    product_last_at = getattr(live, "_product_last_at", "")
                    product_latest = dict(getattr(live, "_product_latest", {}) or {})
                    product_success_count = getattr(live, "_product_success_count", 0)
                    product_failure_count = getattr(live, "_product_failure_count", 0)
            result.append({
                "id": mid,
                "watch_id": info.get("watch_id", ""),
                "chat_status": getattr(live, "_chat_status", "starting"),
                "previous_monitor_id": info.get("previous_monitor_id", ""),
                "restart_interrupted": info.get("restart_interrupted", False),
                "room_url": info["room_url"],
                "room_name": info["live_id"],
                "uptime_seconds": uptime_sec,
                "viewer_count": getattr(live, "_last_viewer_count", 0),
                "status": status,
                "heartbeat": heartbeat,
                "started_at": datetime.datetime.fromtimestamp(info["started_at"]).strftime("%Y-%m-%d %H:%M:%S"),
                "uptime": uptime_str,
                "enable_product": info.get("enable_product", False),
                "product_status": product_status,
                "product_error": product_error,
                "last_product_at": product_last_at,
                "latest_product": product_latest,
                "product_success_count": product_success_count,
                "product_failure_count": product_failure_count,
                "enable_transcribe": info.get("enable_transcribe", False),
                "privacy_mask": info.get("privacy_mask", False),
                "transcribe_status": getattr(live, "_transcribe_status", "idle"),
                "asr_engine": info.get("asr_engine", "auto"),
                "api_profile_id": info.get("api_profile_id", ""),
                "api_model_id": info.get("api_model_id", ""),
                "asr_mode": getattr(live, "_asr_mode", ""),
                "sherpa_streaming": getattr(live, "sherpa_streaming", info.get("sherpa_streaming", False)),
                "whisper_model": info.get("whisper_model", ""),
                "whisper_model_final": info.get("whisper_model_final", ""),
                "transcript_files": getattr(live, "_transcript_files", []),
                "asr_diag": live._asr_snapshot(),
                "monitors_save_failed": _monitors_save_failed,
            })
    return result



def trigger_final_transcribe(monitor_id: str) -> dict:
    """Stop a live monitor and let the unified finalizer run the final pass.

    精转不再与正在写入的 WebSocket/JSONL 并行执行。调用此接口等同于
    “停止监听并收尾”，由同一条写屏障、导出和 ASR 生命周期保证结果一致。
    """
    with registry.lock:
        info = registry.monitors.get(monitor_id)
    if info is None:
        raise ValueError("监控不存在或已结束")
    live_obj = info["live_obj"]
    if not getattr(live_obj, "enable_transcribe", False):
        raise ValueError("该监控未开启语音转写")
    _finalize_monitor(monitor_id, reason="manual_finalize")
    return {"monitor_id": monitor_id, "status": "finalizing"}


def switch_speaker_mode(monitor_id: str, mode: str) -> dict:
    """Update the configured speaker mode for subsequent live ASR records."""
    normalized_mode = (mode or "").strip().lower()
    if normalized_mode != "all":
        raise ValueError("当前未提供说话人识别，仅支持所有语音")
    with registry.lock:
        info = registry.monitors.get(monitor_id)
        if info is None:
            raise ValueError("监控不存在或已结束")
        live_obj = info["live_obj"]
        with live_obj._speaker_lock:
            live_obj.speaker_mode = normalized_mode
        info["speaker_mode"] = normalized_mode
    return {"monitor_id": monitor_id, "speaker_mode": normalized_mode}


def set_sherpa_streaming(monitor_id: str, enabled: bool) -> dict:
    """热切换 sherpa 引擎的流式粗转开关（立即生效，无需重启监控）。

    仅对 sherpa 引擎（显式选择或 auto 实际命中）且转写管线已启动的监控有效；
    引擎未加载流式模型时，开关在下次分片处理时才实际生效（惰性加载）。
    """
    from services.asr.providers.sherpa_onnx import SherpaOnnxEngine

    with registry.lock:
        info = registry.monitors.get(monitor_id)
        if info is None:
            raise ValueError("监控不存在或已结束")
        live_obj = info["live_obj"]
        # auto 模式实际跑 sherpa 的监控同样允许切换
        is_sherpa = info.get("asr_engine") == "sherpa" or getattr(live_obj, "_asr_mode", "") == "sherpa"
        if not is_sherpa:
            raise ValueError("仅 sherpa 引擎支持流式粗转开关")
        live_obj.sherpa_streaming = enabled
        info["sherpa_streaming"] = enabled
        pipeline = getattr(live_obj, "_pipeline", None)
        engine = getattr(pipeline, "engine", None) if pipeline else None
        applied = isinstance(engine, SherpaOnnxEngine)
        if applied:
            engine.streaming_enabled = enabled
    return {"monitor_id": monitor_id, "sherpa_streaming": enabled, "applied": applied}


def remove_monitor(monitor_id: str) -> bool:
    """停止并移除监控，停止前自动导出日志 CSV。"""
    with registry.lock:
        if monitor_id not in registry.monitors:
            return False
    _finalize_monitor(monitor_id, reason="removed")
    return True


def get_monitor_logs(monitor_id: str) -> list[str]:
    """获取指定监控的日志列表。"""
    with registry.lock:
        info = registry.monitors.get(monitor_id)
        if info is None:
            return []
        return [
            item.get("line", str(item)) if isinstance(item, dict) else str(item)
            for item in info.get("log_buffer", [])
        ]


def get_all_monitor_logs(limit: int = 200, monitor_id: str | None = None) -> list[dict[str, str]]:
    """Return a bounded, display-ready snapshot of active monitor logs."""
    limit = max(1, min(limit, 500))
    with registry.lock:
        records: list[dict[str, str]] = []
        for mid, info in registry.monitors.items():
            if monitor_id and mid != monitor_id:
                continue
            room_name = str(info.get("live_id") or info.get("room_url") or mid)
            for item in info.get("log_buffer", []):
                if isinstance(item, dict):
                    record = dict(item)
                    record.setdefault("monitor_id", mid)
                    record.setdefault("room_name", room_name)
                    record.update(normalize_log_record(record))
                    record["cursor"] = _log_cursor(record)
                    records.append(record)
                else:
                    records.append({
                        "monitor_id": mid,
                        "room_name": room_name,
                        "line": str(item),
                    })

    records.sort(key=lambda item: _record_key(item) if item.get("timestamp") else (item["line"][:10], ""))
    return records[-limit:]


def get_paged_monitor_logs(
    limit: int = 300,
    monitor_id: str | None = None,
    before: str | None = None,
) -> tuple[list[dict], str | None, bool]:
    """Return the latest window or one older, time-cursor based page of logs."""
    limit = max(1, min(limit, 300))
    if before:
        with registry.lock:
            log_paths = [
                Path(info["log_path"])
                for mid, info in registry.monitors.items()
                if (not monitor_id or mid == monitor_id) and info.get("log_path")
            ]
        records, has_more = _read_historical_logs(log_paths, limit, before)
    else:
        records = get_all_monitor_logs(limit=limit, monitor_id=monitor_id)
        has_more = len(records) >= limit

    next_before = _log_cursor(records[0]) if records and records[0].get("timestamp") else None
    return records, next_before, has_more

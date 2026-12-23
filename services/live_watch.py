"""Persistent room subscriptions, independent from one broadcast's capture task.

Callbacks own platform requests and capture resources. This manager only decides
when to start/finish a session; an unavailable probe never means a room is offline.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path


_CONFIG_KEYS = {
    "room_url", "enable_chat", "enable_gift", "enable_viewer", "enable_product",
    "enable_record", "enable_transcribe", "privacy_mask", "asr_engine",
    "api_profile_id", "api_model_id", "speaker_mode", "whisper_model",
    "whisper_model_final", "sherpa_streaming", "output_dir", "interval_seconds",
}
_ACTIVE = {"starting", "running", "lost"}
_CLOSING = {"closing", "finalizing", "stopping"}
_LOGGER = logging.getLogger(__name__)


class LiveWatchError(ValueError):
    """A subscription cannot be changed safely."""


class LiveWatchManager:
    def __init__(self, path, probe, start_monitor, stop_monitor, monitor_state,
                 max_watches=10, clock=time.time):
        self.path = Path(path)
        self.probe = probe
        self.start_monitor = start_monitor
        self.stop_monitor = stop_monitor
        self.monitor_state = monitor_state
        self.max_watches = max_watches
        self.clock = clock
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._watches = {}
        self._generations = {}
        self._workers = {}
        self._worker_rooms = {}
        self._stop_threads = set()
        self._closing_ids = set()
        self._thread = None
        self._stopping = False
        self._load_error = ""
        self._storage_error = ""
        self._load()

    @staticmethod
    def _config(config):
        if not isinstance(config, dict) or set(config) - _CONFIG_KEYS:
            raise LiveWatchError("守候配置含不支持的字段")
        config = copy.deepcopy(config)
        room = str(config.get("room_url", "")).strip()
        match = re.fullmatch(r"(?:https?://live\.douyin\.com/)?([0-9]+)/?", room)
        if not match:
            raise LiveWatchError("请输入数字直播间房号或标准直播间链接")
        config["room_url"] = "https://live.douyin.com/" + match.group(1)
        interval = config.get("interval_seconds", 60)
        if isinstance(interval, bool) or not isinstance(interval, int) or not 60 <= interval <= 3600:
            raise LiveWatchError("检测间隔必须是 60 到 3600 秒的整数")
        config["interval_seconds"] = interval
        # Credentials belong to the existing profile service, never this file.
        json.dumps(config, ensure_ascii=False, allow_nan=False)
        return config

    def _new_runtime(self, item):
        now = self.clock()
        return {
            **item, "monitor_id": None, "status": "waiting" if item["enabled"] else "paused",
            "last_checked_at": None, "next_check_at": now if item["enabled"] else None,
            "last_error": "", "chat_status": "idle", "transcribe_status": "idle",
            "offline_count": 0, "unknown_count": 0,
            "interrupted_monitor_id": item.get("active_monitor_id") or None,
        }

    def _load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("watches"), list):
                raise ValueError("配置结构不正确")
            rooms = set()
            for item in data["watches"]:
                if not isinstance(item, dict) or not re.fullmatch(r"[a-f0-9]{32}", str(item.get("id", ""))):
                    raise ValueError("守候标识不正确")
                if not isinstance(item.get("enabled"), bool):
                    raise ValueError("启用状态不正确")
                config = self._config(item.get("config"))
                if item["id"] in self._watches or config["room_url"] in rooms:
                    raise ValueError("配置中有重复直播间")
                last_id = item.get("last_monitor_id")
                if last_id is not None and (not isinstance(last_id, str) or len(last_id) > 128):
                    raise ValueError("历史任务标识不正确")
                active_id = item.get("active_monitor_id")
                if active_id is not None and (not isinstance(active_id, str) or len(active_id) > 128):
                    raise ValueError("未结束任务标识不正确")
                entry = self._new_runtime({"id": item["id"], "config": config,
                                           "enabled": item["enabled"], "last_monitor_id": last_id,
                                           "active_monitor_id": active_id,
                                           "created_at": item.get("created_at")})
                self._watches[entry["id"]] = entry
                self._generations[entry["id"]] = 0
                rooms.add(config["room_url"])
            if len(self._watches) > self.max_watches:
                raise ValueError("守候数量超过当前上限")
        except Exception:
            self._watches.clear()
            self._generations.clear()
            self._load_error = "守候配置读取失败，请修复原文件后重启"
            _LOGGER.exception("Cannot load live watch configuration")

    def _save_locked(self, entries):
        if self._load_error:
            raise LiveWatchError(self._load_error)
        data = {"version": 1, "watches": [
            {key: item.get(key) for key in ("id", "config", "enabled", "last_monitor_id", "active_monitor_id", "created_at")}
            for item in entries.values()
        ]}
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=self.path.name + ".", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, ensure_ascii=False, allow_nan=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._storage_error = ""
        except Exception as exc:
            self._storage_error = "守候配置保存失败，请检查服务器存储后重试"
            _LOGGER.exception("Cannot save live watch configuration")
            raise LiveWatchError(self._storage_error) from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _check_change_locked(self):
        if self._stopping:
            raise LiveWatchError("服务正在关闭，不能修改守候")
        if self._load_error:
            raise LiveWatchError(self._load_error)

    def health(self):
        with self._lock:
            return {"last_error": self._load_error or self._storage_error}

    def create(self, config):
        config = self._config(config)
        with self._lock:
            self._check_change_locked()
            if len(self._watches) >= self.max_watches:
                raise LiveWatchError(f"长期守候数量已达上限（{self.max_watches} 个）")
            if (any(item["config"]["room_url"] == config["room_url"] for item in self._watches.values())
                    or config["room_url"] in self._worker_rooms.values()):
                raise LiveWatchError("该直播间已有长期守候")
            watch_id = uuid.uuid4().hex
            item = self._new_runtime({"id": watch_id, "config": config, "enabled": True,
                                      "last_monitor_id": None, "active_monitor_id": None,
                                      "created_at": self.clock()})
            candidate = {**self._watches, watch_id: item}
            self._save_locked(candidate)
            self._watches = candidate
            self._generations[watch_id] = 0
            self._wake.set()
            return self._public(item)

    def _get_locked(self, watch_id):
        if watch_id not in self._watches:
            raise KeyError("未找到该长期守候")
        return self._watches[watch_id]

    def pause(self, watch_id):
        with self._lock:
            self._check_change_locked()
            item = copy.deepcopy(self._get_locked(watch_id))
            item.update(enabled=False, next_check_at=None, offline_count=0,
                        status="closing" if item["monitor_id"] else "paused")
            candidate = {**self._watches, watch_id: item}
            self._save_locked(candidate)
            self._watches = candidate
            self._generations[watch_id] += 1
            if item["monitor_id"]:
                self._launch_stop_locked(item["monitor_id"], "watch_paused")
            self._wake.set()
            return self._public(item)

    def resume(self, watch_id):
        with self._lock:
            self._check_change_locked()
            item = copy.deepcopy(self._get_locked(watch_id))
            item.update(enabled=True, next_check_at=self.clock(), offline_count=0,
                        unknown_count=0, last_error="")
            if not item["monitor_id"]:
                item["status"] = "waiting"
            candidate = {**self._watches, watch_id: item}
            self._save_locked(candidate)
            self._watches = candidate
            self._generations[watch_id] += 1
            self._wake.set()
            return self._public(item)

    def delete(self, watch_id):
        with self._lock:
            self._check_change_locked()
            item = self._get_locked(watch_id)
            candidate = dict(self._watches)
            candidate.pop(watch_id)
            self._save_locked(candidate)
            self._watches = candidate
            self._generations.pop(watch_id, None)
            if item["monitor_id"]:
                self._launch_stop_locked(item["monitor_id"], "watch_deleted")
            self._wake.set()
            return True

    def pause_monitor(self, monitor_id):
        with self._lock:
            watch_id = next((key for key, item in self._watches.items()
                             if item["monitor_id"] == monitor_id), None)
        if watch_id is None:
            # add_monitor registers resources before its callback returns. The
            # manual stop API can observe that task before we receive its ID.
            state = self.monitor_state(monitor_id)
            if not isinstance(state, dict) or state.get("status") not in _ACTIVE | _CLOSING:
                return None
            watch_id = state.get("watch_id")
            with self._lock:
                item = self._watches.get(watch_id)
                if not item or item["monitor_id"] not in {None, monitor_id}:
                    return None
        if not watch_id:
            return None
        try:
            return self.pause(watch_id)
        except KeyError:
            # Deleting the subscription concurrently already disables restart.
            return None

    @staticmethod
    def _public(item):
        result = copy.deepcopy({key: value for key, value in item.items()
                                if key not in {"offline_count", "unknown_count"}})
        result["room_url"] = item["config"]["room_url"]
        result["interval_seconds"] = item["config"]["interval_seconds"]
        return result

    def _copy_monitor_status(self, item, state):
        if not isinstance(state, dict):
            return
        item["chat_status"] = state.get("chat_status", "idle")
        item["transcribe_status"] = state.get("transcribe_status", "idle")
        item["asr_diag"] = copy.deepcopy(state.get("asr_diag") or {})
        status = state.get("status")
        if status in _CLOSING:
            item["status"] = "closing"
        elif status in _ACTIVE:
            item["status"] = "starting" if status == "starting" else "running"

    def list(self):
        with self._lock:
            active = [(key, item["monitor_id"]) for key, item in self._watches.items() if item["monitor_id"]]
        # Backend callbacks may take locks of their own: do not call under ours.
        for watch_id, monitor_id in active:
            try:
                state = self.monitor_state(monitor_id)
            except Exception:
                continue
            with self._lock:
                item = self._watches.get(watch_id)
                if not item or item["monitor_id"] != monitor_id:
                    continue
                self._copy_monitor_status(item, state)
                if monitor_id in self._closing_ids:
                    item["status"] = "closing"
                if (monitor_id not in self._closing_ids
                        and (not state or state.get("status") not in _ACTIVE | _CLOSING)):
                    self._finish_session_locked(item)
        with self._lock:
            return [self._public(item) for item in self._watches.values()]

    def start(self):
        with self._lock:
            if self._stopping:
                raise LiveWatchError("守候管理器已经关闭")
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name="live-watch-scheduler", daemon=True)
            self._thread.start()

    def stop(self):
        with self._lock:
            self._stopping = True
            self._wake.set()
            scheduler = self._thread
        if scheduler and scheduler is not threading.current_thread():
            scheduler.join()
        # A start that was already in flight must finish or be cancelled before
        # the application's existing shutdown_monitors() drains capture tasks.
        while True:
            with self._lock:
                pending = list(self._workers.values()) + list(self._stop_threads)
            if not pending:
                break
            for worker in pending:
                if worker is not threading.current_thread():
                    worker.join()
        # Record a completed asynchronous drain before a subsequent restart.
        self.list()

    def _loop(self):
        while True:
            self._wake.clear()
            with self._lock:
                if self._stopping:
                    return
                if not self._load_error:
                    for key, item in self._watches.items():
                        if item["enabled"] and key not in self._workers and item["next_check_at"] <= self.clock():
                            worker = threading.Thread(target=self._run_worker, args=(key, self._generations[key]),
                                                      name="live-watch-" + key[:8], daemon=True)
                            self._workers[key] = worker
                            self._worker_rooms[key] = item["config"]["room_url"]
                            worker.start()
            self._wake.wait(1)

    def _valid_locked(self, watch_id, generation):
        return (not self._stopping and watch_id in self._watches
                and self._watches[watch_id]["enabled"]
                and self._generations[watch_id] == generation)

    def _launch_stop_locked(self, monitor_id, reason):
        if monitor_id in self._closing_ids:
            return
        self._closing_ids.add(monitor_id)
        def close():
            try:
                self.stop_monitor(monitor_id, reason)
                state = self.monitor_state(monitor_id)
                if not state or state.get("status") not in _ACTIVE | _CLOSING:
                    with self._lock:
                        for item in self._watches.values():
                            if item["monitor_id"] == monitor_id:
                                self._finish_session_locked(item)
            except Exception as exc:
                with self._lock:
                    for item in self._watches.values():
                        if item["monitor_id"] == monitor_id:
                            item["last_error"] = "场次收尾失败：" + str(exc)[:180]
            finally:
                with self._lock:
                    self._stop_threads.discard(threading.current_thread())
                    self._closing_ids.discard(monitor_id)
                self._wake.set()
        worker = threading.Thread(target=close, name="live-watch-close-" + str(monitor_id), daemon=True)
        self._stop_threads.add(worker)
        worker.start()

    def _finish_session_locked(self, item):
        """Keep history, clear the durable open-session marker only after drain."""
        item.update(monitor_id=None, active_monitor_id=None, interrupted_monitor_id=None,
                    status="waiting" if item["enabled"] else "paused", offline_count=0,
                    next_check_at=self.clock() if item["enabled"] else None)
        try:
            self._save_locked(self._watches)
            return True
        except LiveWatchError:
            item["last_error"] = self._storage_error
            if item["enabled"]:
                item["status"] = "error"
                item["next_check_at"] = self.clock() + item["config"]["interval_seconds"]
            return False

    def _run_worker(self, watch_id, generation):
        try:
            self._check_watch(watch_id, generation)
        except Exception as exc:
            with self._lock:
                if self._valid_locked(watch_id, generation):
                    item = self._watches[watch_id]
                    item.update(status="error", last_error=str(exc)[:200], offline_count=0,
                                next_check_at=self.clock() + item["config"]["interval_seconds"])
        finally:
            with self._lock:
                self._workers.pop(watch_id, None)
                self._worker_rooms.pop(watch_id, None)
            self._wake.set()

    def _check_watch(self, watch_id, generation):
        with self._lock:
            if not self._valid_locked(watch_id, generation):
                return
            monitor_id = self._watches[watch_id]["monitor_id"]
        if monitor_id:
            state = self.monitor_state(monitor_id)
            with self._lock:
                if not self._valid_locked(watch_id, generation):
                    return
                item = self._watches[watch_id]
                self._copy_monitor_status(item, state)
                if monitor_id in self._closing_ids or state and state.get("status") in _CLOSING:
                    item["status"] = "closing"
                    item["next_check_at"] = self.clock() + 5
                    return
                if not state or state.get("status") not in _ACTIVE:
                    if not self._finish_session_locked(item):
                        return
                    monitor_id = None
        with self._lock:
            if not self._valid_locked(watch_id, generation):
                return
            room_url = self._watches[watch_id]["config"]["room_url"]
        try:
            result = self.probe(room_url)
            if not isinstance(result, dict) or result.get("state") not in {"live", "offline", "unknown"}:
                result = {"state": "unknown", "error": "直播状态探测返回无效结果"}
        except Exception as exc:
            result = {"state": "unknown", "error": str(exc)[:200]}
        start_config = None
        with self._lock:
            if not self._valid_locked(watch_id, generation):
                return
            item = self._watches[watch_id]
            now = self.clock()
            interval = item["config"]["interval_seconds"]
            item.update(last_checked_at=now, next_check_at=now + interval)
            if result["state"] == "unknown":
                item.update(offline_count=0, unknown_count=min(item["unknown_count"] + 1, 6),
                            last_error=str(result.get("error") or "无法判断直播状态")[:200])
                item["next_check_at"] = now + max(interval, min(300, interval * 2 ** (item["unknown_count"] - 1)))
                if not monitor_id:
                    item["status"] = "error"
                return
            item.update(unknown_count=0, last_error="")
            if result["state"] == "offline":
                item["offline_count"] += 1
                if monitor_id and item["offline_count"] >= 2:
                    item.update(status="closing", next_check_at=now + 5)
                    self._launch_stop_locked(monitor_id, "offline")
                elif not monitor_id:
                    item["status"] = "waiting"
                    if item.get("active_monitor_id") and item["offline_count"] >= 2:
                        self._finish_session_locked(item)
                return
            item["offline_count"] = 0
            if monitor_id:
                return
            if self._storage_error:
                item.update(status="error", last_error=self._storage_error)
                return
            item["status"] = "starting"
            start_config = {**copy.deepcopy(item["config"]), "watch_id": watch_id,
                            "previous_monitor_id": item["last_monitor_id"],
                            "restart_interrupted": bool(item["interrupted_monitor_id"])}
        new_id = self.start_monitor(start_config)
        if not isinstance(new_id, str) or not new_id:
            raise LiveWatchError("启动监听未返回有效任务标识")
        with self._lock:
            item = self._watches.get(watch_id)
            if not self._valid_locked(watch_id, generation):
                self._launch_stop_locked(new_id, "watch_cancelled")
                return
            item.update(monitor_id=new_id, last_monitor_id=new_id, active_monitor_id=new_id,
                        status="running", interrupted_monitor_id=None)
            try:
                self._save_locked(self._watches)
            except LiveWatchError:
                item.update(status="closing", last_error=self._storage_error)
                self._launch_stop_locked(new_id, "watch_persist_failed")

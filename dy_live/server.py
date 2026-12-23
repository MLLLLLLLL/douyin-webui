
import argparse

import datetime
import gzip
import hashlib
import json

import re
import tempfile
import weakref

import sys

import threading

import time
import queue

from pathlib import Path

from urllib.parse import urlencode
import os

ROOT_DIR = Path(__file__).resolve().parents[1]

if str(ROOT_DIR) not in sys.path:

    sys.path.insert(0, str(ROOT_DIR))

from websocket import WebSocketApp

import static.Live_pb2 as Live_pb2

import asyncio

from services.collect.api import DouyinAPI

from request_builder.params import Params

from douyin_get.douyin.request_prep import WEB_FINGERPRINT

from services.collect import runtime as common_util

from utils.dy_util import generate_signature

from utils.live_compliance import mask_identifier_optional, mask_nickname_optional

from utils.runtime_io import configure_utf8_stdio

from utils.filename_safety import safe_component

configure_utf8_stdio()

from services.asr import ASRConfig, ChunkInfo
from services.asr.local_whisper import LocalWhisperEngine
from services.asr.cloud_asr import CloudASREngine
from services.asr.pipeline import TranscriptionPipeline
from dy_live.audio_capture import (AudioCapturer, StreamExpiredError, cleanup_audio_files,
                                  cleanup_marked_cloud_audio, is_link_or_reparse, mark_cloud_audio)
from dy_live.transcript_writers import is_transcript_record

# 日志格式归一与游标是无状态纯函数，统一由 log_format 提供；
# 这里沿用既有内部名，调用方无需改动。
from dy_live.log_format import (
    LIVE_LOG_CSV_HEADERS,
    log_segments as _log_segments,
    normalize_log_record,
    parse_live_start as _parse_live_start,
    safe_csv_cell as _safe_csv_cell,
)

# 日志落盘句柄与轮转由 log_store 统一持有；这里沿用既有内部名。
# 这些函数是 server 的对外 API（api.live 与测试从中导入），故保留 re-export。
from dy_live.inputs import normalize_live_input, resolve_record_dir as _resolve_record_dir
# 生命周期已迁至 monitor_lifecycle；这些名字是 server 的对外 API（路由与测试使用）。
from dy_live.monitor_lifecycle import (  # noqa: F401
    _add_monitor_reserved,
    _auto_stop_monitor,
    _finalize_claimed_monitor,
    _finalize_monitor,
    _forget_cloud_audio_cleanup,
    _forget_recovered_audio_root,
    _generate_monitor_id,
    _release_finalizing_work,
    _remember_cloud_audio_cleanup,
    _retain_finalizing_work,
    _save_monitors,
    add_monitor,
    cleanup_monitors_on_startup,
    cleanup_orphan_cloud_audio,
    get_all_monitor_logs,
    get_monitor_logs,
    get_paged_monitor_logs,
    list_monitors,
    monitor_session_state,
    remove_monitor,
    set_sherpa_streaming,
    shutdown_monitors,
    stop_monitor_session,
    switch_speaker_mode,
    trigger_final_transcribe,
)
from dy_live.history_query import (  # noqa: F401 — api.live 与测试从中导入
    _first_record_timestamp,
    _history_record_predicate,
    get_history_records,
    iter_history_records,
    list_history_sessions,
)
from dy_live.transcript_index import (  # noqa: F401
    _remember_transcript_files,
    collect_transcript_records,
    get_transcript,
    get_transcript_file,
)
from dy_live.session_meta import (  # noqa: F401 — 测试与生命周期使用
    identity_mask_salt as _get_identity_mask_salt,
    read_session_meta as _read_session_meta,
    write_session_manifest as _write_session_manifest,
)
from dy_live.log_store import (
    _resolve_history_paths,
    append_record as _append_log_record,
    close_handle as _close_log_handle,
    detach_handle as _detach_log_handle,
    flush_handle as _flush_log_handle,
    get_handle as _get_log_handle,
    is_open as _log_handle_open,
    iter_persisted_monitor_logs,
)
from douyin_get.douyin.stream_urls import pick_best_url, count_url_candidates

from loguru import logger


def parse_args():

    parser = argparse.ArgumentParser(description="监听指定抖音直播间。")

    parser.add_argument(

        "--live",

        dest="live_input",

        help="直播间链接或直播间房号，例如 https://live.douyin.com/123456789 或 123456789",

    )

    return parser.parse_args()

# —— P2-3 线程本地事件循环复用 ——
# asyncio.run() 每次调用新建并关闭事件循环;重连频繁时反复创建开销大且偶发
# 「Event loop is closed」。改用线程本地 loop 复用:每个线程一个 loop,
# daemon 线程随进程退出自然回收,无需显式关闭。
_loop_local = threading.local()


def _run_async(coro):
    """在当前线程的复用事件循环上运行协程,替代 asyncio.run。"""
    loop = getattr(_loop_local, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _loop_local.loop = loop
    return loop.run_until_complete(coro)


# —— 音频采集重试策略(H10) ——
# 只有「连续」失败达到上限才放弃:一次拉流稳定运行 AUDIO_CAPTURE_STABLE_SECONDS 以上
# 后再失败,视为正常的流地址过期(抖音拉流地址会定期失效),计数归零。
AUDIO_CAPTURE_MAX_RETRIES = 5
AUDIO_CAPTURE_STABLE_SECONDS = 60.0
# 单调时钟以模块属性暴露,测试可用假时钟替换而不必全局 patch time.monotonic
_audio_monotonic = time.monotonic


def _next_consecutive_failures(previous: int, ran_seconds: float,
                               stable_seconds: float = AUDIO_CAPTURE_STABLE_SECONDS) -> int:
    """一次采集以失败结束后,返回新的连续失败计数。

    ``ran_seconds`` 为本次 ``AudioCapturer.run`` 实际运行秒数;跑满 ``stable_seconds``
    说明流本身可用,这次失败不计入(归零),否则在 ``previous`` 上加一。
    """
    if ran_seconds >= stable_seconds:
        return 0
    return previous + 1


class DouyinLive:

    def __init__(self, live_id, auth_, max_reconnects: int = 5, log_callback=None,
                 room_info_callback=None, offline_callback=None, event_callback=None,
                 enable_chat: bool = True, enable_gift: bool = False,
                 enable_viewer: bool = False, enable_product: bool = False,
                 enable_record: bool = False, viewer_interval: int = 30,
                 record_dir: str = "", monitor_id: str = "",
                 enable_transcribe: bool = False, asr_engine: str = "auto",
                 api_profile_id: str = "", api_model_id: str = "",
                 speaker_mode: str = "all",
                 whisper_model: str = "", whisper_model_final: str = "",
                 sherpa_streaming: bool = False,
                 privacy_mask: bool = False,
                 max_room_info_failures: int = 3, watch_id: str = ""):
        self.auth_ = auth_
        self.privacy_mask = privacy_mask
        self.live_input = live_id
        self.live_id = normalize_live_input(live_id)
        self.ws = None
        self.max_reconnects = max_reconnects
        self.max_room_info_failures = max_room_info_failures
        self._stop_requested = False
        self._should_reconnect = False
        self._ws_exit_reason = "ws_exit"
        # W25:重试休眠统一走事件等待,stop 时 set 立即唤醒退出
        self._stop_event = threading.Event()
        # S5:连接成功即清零的重连计数（替代局部变量,on_open 可重置）
        self._reconnect_attempts = 0
        # W22:当前连接 ping 线程的停止信号,on_close 时 set
        self._ping_stop_event = None
        # 建议13:未知消息类型限频输出时间戳（每类型每 60 秒一条）
        self._unknown_msg_ts: dict = {}
        self._log_callback = log_callback
        self._room_info_callback = room_info_callback
        self._offline_callback = offline_callback
        self._event_callback = event_callback
        self.enable_chat = enable_chat
        self.enable_gift = enable_gift
        self.enable_viewer = enable_viewer
        self.enable_product = enable_product
        self.enable_record = enable_record
        self._product_lock = threading.Lock()
        self._product_seen: set[str] = set()
        self._product_status = "waiting" if enable_product else "disabled"
        self._product_last_error = ""
        self._product_last_at = ""
        self._product_latest: dict[str, str] = {}
        self._product_success_count = 0
        self._product_failure_count = 0
        self.viewer_interval = viewer_interval
        self.record_dir = record_dir
        self._monitor_id = monitor_id
        self.watch_id = watch_id
        short_id = re.sub(r"[^A-Za-z0-9]", "", str(self._monitor_id or self.live_id))[-8:] or "live"
        self._session_key = f"{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{self.live_id}_{short_id}"
        self._chat_status = "starting"
        self._chat_thread: threading.Thread | None = None
        self._session_starting = bool(watch_id)
        self._last_viewer_count = 0
        self._stream_url = ""
        self._viewer_thread_started = False
        self._heartbeat_thread_started = False
        self._record_thread_started = False

        # ——— 语音转写 ———
        self.enable_transcribe = enable_transcribe
        self.asr_engine = asr_engine
        self.api_profile_id = api_profile_id
        self.api_model_id = api_model_id
        normalized_speaker_mode = (speaker_mode or "").strip().lower()
        if normalized_speaker_mode != "all":
            raise ValueError("当前未提供说话人识别，仅支持所有语音")
        self.speaker_mode = "all"
        self.whisper_model = whisper_model
        self.whisper_model_final = whisper_model_final
        self.sherpa_streaming = sherpa_streaming
        self._chunk_queue: queue.Queue = queue.Queue()
        self._audio_stop_event = threading.Event()
        self._asr_mode = "disabled"
        self._asr_previous_counts: dict[str, int] = {}
        self._transcribe_status = "idle"
        self._transcript_files: list[str] = []
        self._audio_dir = ""
        self._stream_start_wall: float | None = None
        self._pipeline: TranscriptionPipeline | None = None
        self._speaker_lock = threading.Lock()
        self._audio_thread: threading.Thread | None = None
        self._audio_thread_started = False
        self._voice_start_lock = threading.Lock()
        # Kept on the live session rather than an AudioCapturer instance so a
        # refreshed stream URL cannot reuse chunk filenames or reset offsets.
        self._audio_chunk_index = 0
        self._audio_stream_elapsed = 0.0
        self._finalize_lock = threading.Lock()
        self._finalize_started = False
        self._audio_cleanup_started = False
        self._final_thread = None
        self._cleanup_thread = None
        self._asr_error_lock = threading.RLock()
        # 语音链路诊断信息（供前端展示，替代「静默失败无反馈」）
        self._asr_diag: dict = {
            "engine_mode": "disabled",  # disabled|local|cloud
            "last_error": "",
            "last_error_at": "",
            "stream_url_ok": False,
            "attempts": 0,
        }

    def _log(self, msg: str, event: dict | None = None):
        """输出日志，去掉 ANSI 颜色码，同时写入回调（如有）和控制台。"""
        clean = re.sub(r'\033\[[0-9;]*m', '', msg)
        print(msg)  # terminal 保留颜色
        if event is not None and self._event_callback:
            self._event_callback(clean, event)
        elif self._log_callback:
            self._log_callback(clean)

    def _viewer_identity(self, user) -> dict[str, str]:
        """Extract only the audience identity fields needed by durable live logs."""
        raw = {
            "viewer_nickname": str(getattr(user, "nickname", "") or ""),
            "viewer_user_id": str(getattr(user, "id_str", "") or getattr(user, "id", "") or ""),
            "viewer_display_id": str(getattr(user, "display_id", "") or ""),
            "viewer_sec_uid": str(getattr(user, "sec_uid", "") or ""),
        }
        if not self.privacy_mask:
            return raw
        salt = _get_identity_mask_salt()
        return {
            "viewer_nickname": mask_nickname_optional(raw["viewer_nickname"], True),
            "viewer_user_id": mask_identifier_optional(raw["viewer_user_id"], True, salt),
            "viewer_display_id": mask_identifier_optional(raw["viewer_display_id"], True, salt),
            "viewer_sec_uid": mask_identifier_optional(raw["viewer_sec_uid"], True, salt),
        }

    def _log_interaction(self, action: str, content: str, user, line: str) -> None:
        self._log(line, {
            "message_action": action,
            "message_content": content,
            **self._viewer_identity(user),
        })

    def _set_asr_error(self, msg: str, log: bool = True, *, source: str = ""):
        """记录语音链路错误：更新诊断字段 + 写入前端日志（JSONL）。

        :param log: False 时仅更新诊断字段不写日志（重试循环中避免刷屏）。
        """
        import datetime as _dt
        with self._asr_error_lock:
            self._asr_diag["last_error"] = msg
            self._asr_diag["last_error_at"] = _dt.datetime.now().strftime("%H:%M:%S")
            self._asr_diag["last_error_source"] = source
        if log:
            self._log(f"[语音] {msg}")

    def _nickname(self, nick: str) -> str:
        """隐私脱敏开关门面:开启时昵称打码,默认原样返回。"""
        if not self.privacy_mask:
            return nick
        return mask_nickname_optional(nick, True)

    def _handle_product_message(self, item) -> None:
        """Decode the minimal, verified live-shopping payload.

        The first phase intentionally treats every decoded payload as a product
        card.  It does not infer inventory, order, pin, or removal semantics.
        """
        if not self.enable_product:
            return
        try:
            message = Live_pb2.WebcastOecLiveShoppingMessage()
            message.ParseFromString(item.payload)
            shop = getattr(message, "shopData", None)
            if shop is None:
                raise ValueError("商品消息缺少 shopData")

            title = str(getattr(shop, "title", "") or "").strip()
            price = str(getattr(shop, "priceString", "") or "").strip()
            shop_name = str(getattr(shop, "shopName", "") or "").strip()
            shop_url = str(getattr(shop, "shopUrl", "") or "").strip()
            image_url = str(getattr(shop, "imageUrl", "") or "").strip()
            if not title and not price:
                raise ValueError("商品消息未解析出标题或价格")

            message_id = str(getattr(item, "msgId", getattr(item, "msg_id", 0)) or "")
            fingerprint = "|".join((title, price, shop_name, shop_url))
            dedup_key = message_id if message_id != "0" else hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
            with self._product_lock:
                if dedup_key in self._product_seen:
                    return
                self._product_seen.add(dedup_key)
                if len(self._product_seen) > 2000:
                    self._product_seen.pop()
                self._product_status = "supported"
                self._product_success_count += 1
                self._product_last_error = ""
                self._product_last_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
                self._product_latest = {
                    "event_type": "product_card",
                    "message_id": message_id,
                    "product_title": title,
                    "product_price_string": price,
                    "product_shop_name": shop_name,
                    "product_shop_url": shop_url,
                    "product_image_url": image_url,
                    "schema_version": "1",
                }
                product_event = dict(self._product_latest)

            details = " / ".join(part for part in (title, price, shop_name) if part)
            self._log(f"[商品] {details or '商品卡'}", {
                "message_action": "商品",
                "message_content": details or "商品卡",
                **product_event,
            })
        except Exception as exc:
            safe_error = (str(exc)[:120] or type(exc).__name__)
            with self._product_lock:
                self._product_status = "degraded"
                self._product_failure_count += 1
                self._product_last_error = safe_error
            # Avoid turning a malformed stream into an unbounded log storm.
            if self._product_failure_count == 1 or self._product_failure_count % 20 == 0:
                self._log(f"[商品] 解析失败: {safe_error}")

    def ping(self, ws, stop_event):
        while not self._stop_requested and not stop_event.is_set():
            frame = Live_pb2.PushFrame()
            frame.payloadType = "hb"
            try:
                ws.send(frame.SerializeToString(), opcode=0x02)
                stop_event.wait(5)
            except Exception:
                ws.close()
                break

    def on_open(self, ws):
        if getattr(self, "_stop_requested", False):
            ws.close()
            return
        self._chat_status = "connected"
        self._log("### opened ###")
        # S5:连接成功即清零重连计数（不再累计历史失败次数误杀监控）
        self._reconnect_attempts = 0
        # W22:每次连接创建独立停止信号,on_close set 后旧 ping 线程立即退出
        self._ping_stop_event = threading.Event()
        threading.Thread(target=self.ping, args=(ws, self._ping_stop_event), daemon=True).start()

    def _handle_message_item(self, item) -> None:
        """Decode one push item; a malformed item must not drop its siblings."""
        if item.method == 'WebcastGiftMessage':
            if not self.enable_gift:
                return
            message = Live_pb2.GiftMessage()
            message.ParseFromString(item.payload)
            nickname = self._nickname(message.user.nickname)
            content = f'送给 {self._nickname(message.toUser.nickname)} {message.gift.name} x {message.comboCount}'
            self._log_interaction("礼物", content, message.user, f'[礼物] {nickname} {content}')
        elif item.method == "WebcastChatMessage":
            if not self.enable_chat:
                return
            message = Live_pb2.ChatMessage()
            message.ParseFromString(item.payload)
            nickname = self._nickname(message.user.nickname)
            self._log_interaction("消息", message.content, message.user, f'[消息] {nickname}: {message.content}')
        elif item.method == "WebcastMemberMessage":
            if not self.enable_chat:
                return
            message = Live_pb2.MemberMessage()
            message.ParseFromString(item.payload)
            nickname = self._nickname(message.user.nickname)
            self._log_interaction("进入", "进入直播间", message.user, f'[进入] {nickname} 进入直播间')
        elif item.method == "WebcastLikeMessage":
            if not self.enable_chat:
                return
            message = Live_pb2.LikeMessage()
            message.ParseFromString(item.payload)
            nickname = self._nickname(message.user.nickname)
            content = f'点赞了 {message.count} 次 (共 {message.total})'
            self._log_interaction("点赞", content, message.user, f'[点赞] {nickname} {content}')
        elif item.method == "WebcastSocialMessage":
            if not self.enable_chat:
                return
            message = Live_pb2.SocialMessage()
            message.ParseFromString(item.payload)
            if message.action == 1:
                nickname = self._nickname(message.user.nickname)
                self._log_interaction("关注", "关注主播", message.user, f'[关注] {nickname} 关注主播')
        elif item.method == "WebcastRoomStatsMessage":
            if not self.enable_viewer:
                return
            message = Live_pb2.RoomStatsMessage()
            message.ParseFromString(item.payload)
            count = getattr(message, 'displayValue', 0)
            if count:
                self._last_viewer_count = int(count)
            else:
                import re as _re
                raw = getattr(message, 'displayLong', '') or ''
                m = _re.search(r'([\d.]+)\s*万', raw)
                if m:
                    self._last_viewer_count = int(float(m.group(1)) * 10000)
                else:
                    m = _re.search(r'(\d+)', raw)
                    if m:
                        self._last_viewer_count = int(m.group(1))
            self._log(f'[房间信息] {message.displayLong}')
        elif item.method == "WebcastOecLiveShoppingMessage":
            if self.enable_product:
                self._handle_product_message(item)
        else:
            # 建议13:未知消息类型限频输出,每类型每 60 秒最多一条
            now = time.time()
            if now - self._unknown_msg_ts.get(item.method, 0) >= 60:
                self._unknown_msg_ts[item.method] = now
                hex_sample = item.payload[:200].hex() if len(item.payload) > 0 else '(empty)'
                print(f'[未知消息] method={item.method} payload_len={len(item.payload)} hex_head={hex_sample}')

    def on_message(self, ws, message):
        try:
            frame = Live_pb2.PushFrame()
            frame.ParseFromString(message)
            origin_bytes = gzip.decompress(frame.payload)
            response = Live_pb2.LiveResponse()
            response.ParseFromString(origin_bytes)
            if response.needAck:
                s = Live_pb2.PushFrame()
                s.payloadType = "ack"
                s.payload = response.internalExt.encode('utf-8')
                s.logId = frame.logId
                try:
                    ws.send(s.SerializeToString(), opcode=0x02)
                except Exception as exc:
                    # ACK 失败不应吞掉同一帧已经收到的业务事件。
                    self._log(f'[错误] ACK 发送失败: {(str(exc)[:120] or type(exc).__name__)}')
            for item in response.messagesList:
                try:
                    self._handle_message_item(item)
                except Exception as exc:
                    safe_error = (str(exc)[:120] or type(exc).__name__)
                    self._log(f'[错误] 消息解析失败({getattr(item, "method", "unknown")}): {safe_error}')
        except Exception as e:
            self._log(f'[错误] {e}')

    def on_error(self, ws, error):
        self._log(f'[错误] WebSocket 错误: {error}')

    def on_close(self, ws, close_status_code, close_msg):
        self._chat_status = "stopped" if self._stop_requested else "retrying"
        self._log(f'[连接] 已关闭 (code={close_status_code}, msg={close_msg})')
        # W22:通知 ping 线程立即退出
        if getattr(self, "_ping_stop_event", None) is not None:
            self._ping_stop_event.set()
        # W26:1000 为正常关闭（直播自然结束/主动 stop）,不再重连;仅异常断开才重连
        if close_status_code == 1000:
            self._ws_exit_reason = "normal_close"
            self._should_reconnect = False
        else:
            self._ws_exit_reason = "connection_lost"
            self._should_reconnect = not self._stop_requested

    def stop(self):
        # Serialize stopping with a watch owner's audio restart.
        with getattr(self, "_voice_start_lock", threading.Lock()):
            self._stop_requested = True
            self._should_reconnect = False
            if getattr(self, "_stop_event", None) is not None:
                self._stop_event.set()
            if getattr(self, "watch_id", ""):
                self._audio_stop_event.set()
        if self.ws:
            self.ws.close()
        chat = getattr(self, "_chat_thread", None)
        if chat is not None and chat is not threading.current_thread() and chat.is_alive():
            chat.join(timeout=30)
        self._chat_status = "stopped"

    def _load_live_room_info(self):
        async def _fetch():
            async with DouyinAPI(self.auth_.cookie_str) as api:
                return await api.fetch_live_info(self.live_id)
        room_info = _run_async(_fetch())  # P2-3:复用线程本地事件循环
        if not room_info or not isinstance(room_info, dict):
            raise ValueError(f"未获取到直播间信息，请检查链接或 Cookie 是否有效: {self.live_input}")
        if self._room_info_callback:
            self._room_info_callback(room_info)
        room_status = str(room_info.get('room_status', ''))
        if room_status and room_status not in {'2'}:
            self._log(f"直播间当前不是直播中状态，停止监听: {room_status}")
            return None
        return room_info

    def _heartbeat_sampler(self):
        """后台线程:定期更新状态文件心跳,供失联判定(P0-4)。

        独立于 viewer 采样线程:即使 enable_viewer=False 也保持心跳,
        避免「无人数采样」的监控被误判失联。
        当主监听线程死亡(finalize/kill/异常退出)时停止心跳,
        使 heartbeat 停滞 → 90s 后被判定失联,而非永久「running」。
        """
        import time as _time
        while not self._stop_requested:
            _time.sleep(self.viewer_interval)
            if self._stop_requested:
                break
            monitor_id = self._monitor_id or self.live_id
            with registry.lock:
                info = registry.monitors.get(monitor_id)
                if info is None:
                    break  # 已 finalize,心跳线程退出
                thread = info.get("thread")
                if thread is not None and not thread.is_alive():
                    break  # 主监听线程已死,停止心跳以便失联判定
                info["heartbeat"] = _time.time()
            _save_monitors()

    def _viewer_sampler(self):
        """后台线程：定期采样并记录观看人数。"""
        import time as _time
        while not self._stop_requested:
            _time.sleep(self.viewer_interval)
            if not self._stop_requested and self.enable_viewer:
                self._log(f'[观看人数] {self._last_viewer_count}')

    def _record_root(self) -> str:
        return _resolve_record_dir(self.record_dir)

    def _session_dir(self) -> str:
        key = getattr(self, "_session_key", "")
        if not key:
            live_id = str(getattr(self, "live_id", "live") or "live")
            short_id = re.sub(r"[^A-Za-z0-9]", "", str(getattr(self, "_monitor_id", "") or live_id))[-8:] or "live"
            key = f"{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{live_id}_{short_id}"
            self._session_key = key
        return os.path.join(self._record_root(), key)

    def _record_path(self) -> str:
        return os.path.join(self._session_dir(), "recording.flv")

    def _audio_dir_path(self) -> str:
        return os.path.join(self._session_dir(), "audio")

    def _fetch_stream_url(self) -> str:
        """获取直播流 URL。返回空字符串时无法录制。"""
        try:
            import shutil
            if shutil.which('streamlink'):
                return '__STREAMLINK__'
            self._log('[录制] 未安装 streamlink，请执行 pip install streamlink 后重试')
            return ""
        except Exception as e:
            self._log(f'[录制] 获取流地址异常: {e}')
            return ""

    def _recorder(self, monitor_id: str):
        """后台线程：通过 streamlink 下载直播流并写入文件。"""
        import time as _time, os as _os, subprocess

        # W25:防御性确保 _stop_event 存在（__new__ 构造/旧实例兜底）
        if getattr(self, "_stop_event", None) is None:
            self._stop_event = threading.Event()

        session_dir = self._session_dir()
        _os.makedirs(session_dir, exist_ok=True)
        file_path = self._record_path()
        working_path = file_path + ".part"
        updated_state = False
        with registry.lock:
            info = registry.monitors.get(monitor_id)
            if info is not None:
                info["session_dir"] = session_dir
                info["record_file"] = file_path
                updated_state = True
        if updated_state:
            _save_monitors()

        retry_count = 0
        max_retries = 5
        recorded = False
        producer_unclosed = False

        while not self._stop_requested and retry_count <= max_retries:
            stream_url = self._fetch_stream_url()
            if not stream_url:
                self._log('[录制] 未获取到流地址，录制未启动')
                break

            self._log(f'[录制] 开始录制 -> {file_path}')
            attempt_started = _time.monotonic()
            try:
                cmd = [
                    'streamlink',
                    f'https://live.douyin.com/{self.live_id}',
                    'best', '-O'
                ]
                with open(working_path, 'ab') as f:
                    # S6:stderr 丢弃,避免 64KB 管道写满阻塞 streamlink
                    proc = subprocess.Popen(cmd, stdout=f, stderr=subprocess.DEVNULL, encoding=None)
                    recorded = True
                    try:
                        while proc.poll() is None and not self._stop_requested:
                            _time.sleep(1)
                    finally:
                        # A child owns an inherited file handle. Reap it before
                        # closing ours; a closed parent FD alone is not completion.
                        try:
                            try:
                                if proc.poll() is None:
                                    proc.terminate()
                                returncode = proc.wait(timeout=10)
                            except Exception:
                                proc.kill()
                                returncode = proc.wait(timeout=10)
                        except Exception:
                            producer_unclosed = True
                            raise
                if returncode == 0:
                    # S4:streamlink 正常退出(直播自然结束),不再重连
                    self._log(f'[录制] 直播结束，已停止: {file_path}')
                    break
                # 稳定录制(≥60s)后断流不应累计到重试上限，否则长时间守候会因
                # 零星网络抖动累计 5 次而永久停录；策略与音频侧一致。
                if _time.monotonic() - attempt_started >= 60:
                    retry_count = 0
                # S4:非 0 退出计入重试并指数退避(3*2^(n-1) 上限 60s)
                retry_count += 1
                if retry_count <= max_retries:
                    delay = min(60, 3 * (2 ** (retry_count - 1)))
                    self._log(f'[录制] streamlink 异常退出 (code={returncode})，{delay} 秒后重连 ({retry_count}/{max_retries})')
                    if self._stop_event.wait(delay):
                        break
                else:
                    self._log('[录制] 重连失败，录制停止')
            except Exception as e:
                self._log(f'[录制] 异常: {e}')
                if producer_unclosed:
                    # Keep the working file private and do not start another
                    # producer while the previous process may still be writing.
                    return
                if _time.monotonic() - attempt_started >= 60:
                    retry_count = 0
                retry_count += 1
                if retry_count <= max_retries:
                    delay = min(60, 3 * (2 ** (retry_count - 1)))
                    self._log(f'[录制] {delay} 秒后重连 ({retry_count}/{max_retries})')
                    if self._stop_event.wait(delay):
                        break

                else:
                    self._log('[录制] 重连失败，录制停止')

        if retry_count > max_retries:
            self._log('[录制] 已达到最大重试次数，录制停止')

        # Only a reaped producer and closed output can replace the previous
        # final file. Active .part files cannot become transcribe path sources.
        if recorded and f.closed:
            try:
                if _os.path.getsize(working_path) > 0:
                    _os.replace(working_path, file_path)
                    from utils.media_catalog import register_media_file
                    register_media_file(file_path, source="live")
            except OSError as e:
                self._log(f'[录制] 保存最终录像失败: {e}')

    def _get_audio_stream_url(self, log_error: bool = True) -> str:
        """获取音频拉流地址，同时记录 stream_start_wall

        :param log_error: False 时失败仅更新诊断字段，不重复写日志（重试循环用）。
        """
        self._asr_diag.update(stream_url_ok=False, source_offline=False)
        try:
            async def _fetch():
                async with DouyinAPI(self.auth_.cookie_str) as api:
                    return await api.fetch_live_info(self.live_id)
            room_info = _run_async(_fetch())  # P2-3:复用线程本地事件循环
            if not room_info:
                logger.warning("[语音] fetch_live_info 返回空")
                self._set_asr_error("直播间信息获取失败（接口返回空），语音转写无法启动", log=log_error, source="capture")
                return ""
            if room_info.get("room_id") and str(room_info.get("room_status")) == "4":
                self._asr_diag["source_offline"] = True
                with self._asr_error_lock:
                    if (self._asr_diag.get("last_error_source") == "capture"
                            and not self._asr_diag.get("error_code") and not self._asr_diag.get("fatal_error")):
                        self._asr_diag.update(last_error="", last_error_at="", last_error_source="")
                return ""
            if room_info and room_info.get("stream_urls"):
                urls = room_info["stream_urls"]
                candidates = count_url_candidates(urls)
                logger.info(f"[语音] 解析到 {candidates} 个拉流地址候选")
                url = pick_best_url(urls)
                if url:
                    self._asr_diag["stream_url_ok"] = True
                    if self._stream_start_wall is None:
                        self._stream_start_wall = time.time()
                    return url
                else:
                    msg = f"解析到 {candidates} 个流地址候选但未选出可用地址"
                    logger.warning(f"[语音] {msg}，flv={list((urls.get('flv') or {}).keys())[:5]} hls={list((urls.get('hls') or {}).keys())[:5]}")
                    self._set_asr_error(msg, log=log_error, source="capture")
            else:
                msg = "未解析到拉流地址（flv/hls），语音转写未启动"
                logger.warning(f"[语音] {msg}，keys: {list(room_info.keys())[:10] if room_info else 'None'}")
                self._set_asr_error(msg, log=log_error, source="capture")
        except Exception as e:
            safe_msg = f"获取音频流地址失败: {str(e)[:120]}"
            logger.warning(f"[语音] {safe_msg}")
            self._set_asr_error(safe_msg, log=log_error, source="capture")
        return ""

    def _audio_capture(self, monitor_id: str):
        """音频采集线程：获取流地址 → AudioCapturer → 捕获异常重试。

        重试预算按「连续失败」计算(H10):拉流稳定运行 AUDIO_CAPTURE_STABLE_SECONDS
        以上再失败视为正常的流地址过期,计数归零;只有连续失败达到
        AUDIO_CAPTURE_MAX_RETRIES 次才置 error 并放弃(弹幕监听不受影响)。
        _asr_diag["attempts"] 仍记录整场累计尝试次数,供诊断条展示。
        """
        if self._pipeline is None:
            self._transcribe_status = "capturing"
        max_retries = AUDIO_CAPTURE_MAX_RETRIES
        attempts = 0
        consecutive_failures = 0
        while consecutive_failures < max_retries:
            if self._audio_stop_event.is_set():
                return
            attempts += 1
            self._asr_diag["attempts"] = attempts
            stream_url = self._get_audio_stream_url(log_error=(attempts == 1))
            if not stream_url:
                if self._asr_diag.get("source_offline"):
                    self._log("[语音] 直播已下播，音频拉流结束")
                    with self._asr_error_lock:
                        if (self._transcribe_status != "finalizing" and not self._asr_diag.get("fatal_error")
                                and not self._asr_diag.get("error_code")):
                            self._transcribe_status = "idle"
                    return
                consecutive_failures += 1
                logger.warning(f"[语音] 未获取到流地址，语音转写未启动 (attempt {attempts})")
                if consecutive_failures > 1:
                    self._log(f"[语音] 获取流地址失败（第 {consecutive_failures}/{max_retries} 次），3 秒后重试")
                if consecutive_failures < max_retries:
                    self._audio_stop_event.wait(3)
                continue

            def _remember_audio_progress(chunk_index: int, stream_elapsed: float) -> None:
                self._audio_chunk_index = chunk_index
                self._audio_stream_elapsed = stream_elapsed
                self._asr_diag["produced_chunks"] = chunk_index

            capturer = AudioCapturer(
                stream_url=stream_url,
                audio_dir=self._audio_dir,
                chunk_queue=self._chunk_queue,
                chunk_duration=20,
                initial_chunk_index=self._audio_chunk_index,
                initial_stream_elapsed=self._audio_stream_elapsed,
                progress_callback=_remember_audio_progress,
                write_full_audio=not self._cloud_audio_is_temporary(),
            )

            run_started = _audio_monotonic()
            try:
                self._log("[语音] 音频拉流已启动")
                capturer.run(self._audio_stop_event)
                # 正常结束（stop 事件触发）
                if self._transcribe_status not in {"finalizing", "error"}:
                    self._transcribe_status = "idle"
                return
            except StreamExpiredError:
                ran_seconds = _audio_monotonic() - run_started
                consecutive_failures = _next_consecutive_failures(consecutive_failures, ran_seconds)
                logger.warning(
                    f"[语音] 流地址过期（本次拉流 {ran_seconds:.0f} 秒），"
                    f"连续失败 {consecutive_failures}/{max_retries}，刷新地址重试"
                )
                self._set_asr_error(
                    f"流地址过期，正在刷新重试（连续失败 {consecutive_failures}/{max_retries}）", log=False, source="capture"
                )
                if consecutive_failures < max_retries:
                    self._audio_stop_event.wait(3)
                continue
            except Exception as e:
                logger.error(f"[语音] 音频采集异常: {e}")
                self._set_asr_error(f"音频采集异常: {str(e)[:120]}", source="capture")
                self._transcribe_status = "error"
                return
            finally:
                self._asr_diag["stream_url_ok"] = False
                # Covers an exception raised after a chunk was persisted but
                # before its progress callback could be observed by callers.
                self._audio_chunk_index = capturer.chunk_index
                self._audio_stream_elapsed = capturer.stream_elapsed

        self._transcribe_status = "error"
        self._set_asr_error(f"音频采集已达最大重试次数 {max_retries}，语音转写已停止", source="capture")

    def _start_pipeline(self) -> bool:
        """创建并启动 ASR 转写管线线程"""
        if self._pipeline is not None and self._pipeline.is_alive():
            return True

        cfg = ASRConfig.from_env()
        cfg.api_profile_id = self.api_profile_id
        cfg.api_model_id = self.api_model_id

        if self.whisper_model:
            cfg.whisper_model = self.whisper_model
        cfg.sherpa_streaming = self.sherpa_streaming

        engine = None
        if self.asr_engine == "sherpa":
            try:
                import importlib.util
                if importlib.util.find_spec("sherpa_onnx") is None:
                    raise RuntimeError("sherpa-onnx 未安装")
                from services.asr.providers.sherpa_onnx import SherpaOnnxEngine, is_sherpa_ready
                if not is_sherpa_ready(cfg):
                    raise RuntimeError("sherpa 模型文件缺失，请先下载模型")
                engine = SherpaOnnxEngine(cfg, precision="rough")
                self._asr_mode = "sherpa"
            except Exception as exc:
                msg = f"sherpa-onnx 引擎不可用，语音转写未启动: {str(exc)[:120]}"
                logger.error(f"[语音] {msg}")
                self._set_asr_error(msg)
                self._transcribe_status = "error"
                return False

        # auto 模式：sherpa 就绪时优先（中文质量与 CPU 速度均优于 whisper），失败静默回退
        if engine is None and self.asr_engine == "auto":
            try:
                import importlib.util
                if importlib.util.find_spec("sherpa_onnx") is None:
                    raise RuntimeError("sherpa-onnx 未安装")
                from services.asr.providers.sherpa_onnx import SherpaOnnxEngine, is_sherpa_ready
                if not is_sherpa_ready(cfg):
                    raise RuntimeError("sherpa 模型未就绪")
                engine = SherpaOnnxEngine(cfg, precision="rough")
                self._asr_mode = "sherpa"
            except Exception as exc:
                logger.info(f"[语音] auto 模式 sherpa 不可用，回退本地 Whisper: {exc}")

        if engine is None and (self.asr_engine == "auto" or self.asr_engine == "local"):
            try:
                import importlib.util
                if importlib.util.find_spec("faster_whisper") is None:
                    raise RuntimeError("faster-whisper 未安装")
                engine = LocalWhisperEngine(cfg, precision="rough")
                self._asr_mode = "local"
            except Exception as exc:
                if self.asr_engine == "local":
                    msg = f"本地 Whisper 不可用，语音转写未启动: {str(exc)[:120]}"
                    logger.error(f"[语音] {msg}")
                    self._set_asr_error(msg)
                    self._transcribe_status = "error"
                    return False
                # auto 模式回退到云端
                self._log("[语音] 本地 Whisper 不可用，自动回退云端")
                self.asr_engine = "cloud"

        if self.asr_engine == "cloud":
            try:
                engine = CloudASREngine(cfg)
                # 立即解析 provider：未配置直播云转写模型 / 协议不支持 / Key 缺失时
                # 在这里就失败并给出可读提示，而不是每个分片各报一次 warning
                engine.prepare()
                self._asr_mode = "cloud"
            except Exception as e:
                msg = f"云端 ASR 不可用: {str(e)[:160]}"
                logger.error(f"[语音] {msg}")
                self._set_asr_error(msg)
                self._transcribe_status = "error"
                return False

        if engine is None:
            msg = "未选择可用的 ASR 引擎"
            logger.error(f"[语音] {msg}")
            self._set_asr_error(msg)
            self._transcribe_status = "error"
            return False

        self._asr_diag["engine_mode"] = self._asr_mode
        self._log(f"[语音] 转写引擎已就绪: {self._asr_mode}")

        # 创建 log_fn 闭包（类似现有 _log_line 模式）
        log_path = registry.monitors.get(self._monitor_id, {}).get("log_path")
        monitor_id = self._monitor_id
        log_buffer = registry.monitors.get(self._monitor_id, {}).get("log_buffer", [])

        def _voice_log_fn(record: dict) -> bool:
            record["monitor_id"] = monitor_id
            record["room_name"] = self.live_id
            record["message_time"] = record.get("timestamp", "")[11:19] if len(record.get("timestamp", "")) > 11 else ""
            record["line"] = f"[{record['message_time']}] [语音] {record['message_content']}"
            if log_path:
                return _store_monitor_record(monitor_id, Path(log_path), log_buffer, record)
            return False

        if getattr(self, "watch_id", "") and isinstance(self._pipeline, TranscriptionPipeline):
            for key, value in self._pipeline.stats.items():
                if key.endswith("_chunks") and key not in {"queued_chunks", "in_flight_chunks"}:
                    self._asr_previous_counts[key] = self._asr_previous_counts.get(key, 0) + value
        self._pipeline = TranscriptionPipeline(
            chunk_queue=self._chunk_queue,
            engine=engine,
            log_fn=_voice_log_fn,
            stream_start_wall=self._stream_start_wall or time.time(),
            cfg=cfg,
            release_chunk=self._release_audio_chunk if self._cloud_audio_is_temporary() else None,
            on_event=self._on_pipeline_event,
        )
        self._pipeline.start()
        self._transcribe_status = "transcribing"
        return True

    def _cloud_audio_is_temporary(self) -> bool:
        return getattr(self, "_asr_mode", "") == "cloud" or getattr(self, "asr_engine", "") == "cloud"

    def _on_pipeline_event(self, event: dict) -> None:
        self._update_pipeline_stats(event["stats"])
        kind = event["kind"]
        if kind in {"failed", "dropped", "abandoned"}:
            self._asr_diag["incomplete"] = True
            missing = self._asr_diag.setdefault("missing_ranges", [])
            missing.append({"index": event["index"], "start_offset": event["start_offset"],
                            "duration": event["duration"], "reason": kind})
            del missing[:-20]
            with self._asr_error_lock:
                if not (kind == "abandoned" and self._asr_diag.get("fatal_error")):
                    self._set_asr_error(event["error"] or "识别未完成")
                    self._asr_diag["error_code"] = event["code"] or kind
                if self._transcribe_status not in {"finalizing", "done"}:
                    self._transcribe_status = "error"
            if event["fatal"]:
                with getattr(self, "_voice_start_lock", threading.Lock()):
                    self._asr_diag["fatal_error"] = (
                        not getattr(self, "watch_id", "") or event["code"] == "authentication_failed"
                    )
                    self._audio_stop_event.set()
                    if self._transcribe_status not in {"finalizing", "done"}:
                        self._transcribe_status = "error"
                    if getattr(self, "watch_id", "") and self._pipeline is not None:
                        self._pipeline.stop()
        elif kind in {"success", "silence"}:
            with self._asr_error_lock:
                if not self._asr_diag.get("fatal_error"):
                    self._asr_diag.update(last_error="", last_error_at="", last_error_source="", error_code="")
                    if self._transcribe_status not in {"finalizing", "done"}:
                        self._transcribe_status = "transcribing"

    def _update_pipeline_stats(self, stats: dict) -> None:
        previous = getattr(self, "_asr_previous_counts", {})
        self._asr_diag.update({key: value + previous[key] if key in previous else value
                              for key, value in stats.items()})

    def _asr_snapshot(self) -> dict:
        if self._pipeline is not None and isinstance(self._pipeline, TranscriptionPipeline):
            self._update_pipeline_stats(self._pipeline.stats)
            if any(self._asr_diag.get(key) for key in ("failed_chunks", "dropped_chunks", "abandoned_chunks")):
                self._asr_diag["incomplete"] = True
        return dict(self._asr_diag)

    def _release_audio_chunk(self, chunk: ChunkInfo) -> None:
        if self._audio_dir:
            cleanup_audio_files(self._audio_dir, chunk.path)

    def _set_final_export_error(self, exc: Exception) -> None:
        self._asr_diag.update(final_export_error=str(exc)[:200], error_code="final_export_failed")
        self._set_asr_error(f"收尾导出失败: {str(exc)[:120]}")
        self._transcribe_status = "error"

    def _cleanup_cloud_audio(self, monitor_id: str, log_path=None) -> None:
        """Defer audio deletion until both producer and recognizer have exited."""
        if not self._cloud_audio_is_temporary() or not getattr(self, "_audio_dir", ""):
            return
        with self._finalize_lock:
            if self._audio_cleanup_started:
                return
            self._audio_cleanup_started = True
        audio_dir = self._audio_dir
        workers = [worker for worker in (self._audio_thread, self._pipeline) if worker is not None]

        def clean_after_workers() -> None:
            try:
                for worker in workers:
                    if worker is not threading.current_thread() and worker.is_alive():
                        worker.join()
                if any(worker.is_alive() for worker in workers):
                    raise RuntimeError("音频线程尚未退出，暂不清理")
                had_pending = not self._chunk_queue.empty()
                if isinstance(self._pipeline, TranscriptionPipeline):
                    self._pipeline.abandon_pending()
                else:
                    while not self._chunk_queue.empty():
                        chunk = self._chunk_queue.get_nowait()
                        stats = {**self._asr_diag, "queued_chunks": self._chunk_queue.qsize(),
                                 "abandoned_chunks": self._asr_diag.get("abandoned_chunks", 0) + 1}
                        self._on_pipeline_event({"kind": "abandoned", "index": chunk.index,
                            "start_offset": chunk.stream_elapsed_start, "duration": chunk.duration,
                            "error": "识别管线已退出，分片未完成", "code": "abandoned",
                            "fatal": False, "stats": stats})
                        self._release_audio_chunk(chunk)
                with registry.lock:
                    draining = registry.draining.pop(monitor_id, None)
                if draining is not None:
                    _seal_monitor_writes(draining)
                if self._asr_diag.get("drained") is False or had_pending:
                    self._asr_diag.update(drained=self._chunk_queue.empty(), pending_chunks=self._chunk_queue.qsize(),
                                          audio_still_running=False, asr_still_running=False)
                    self._asr_snapshot()
                    try:
                        if log_path:
                            _flush_log_handle(Path(log_path))
                            self._write_live_transcripts(monitor_id, log_path, "cloud", "realtime")
                            export_monitor_logs(monitor_id)
                    except Exception as exc:
                        self._set_final_export_error(exc)
                        logger.error(f"[ASR] 场次 {monitor_id} 收尾导出失败: {exc}")
                    else:
                        self._asr_diag.pop("final_export_error", None)
                        self._transcribe_status = "error" if self._asr_diag.get("incomplete") else "done"
                        if not self._asr_diag.get("incomplete") and self._asr_diag.get("error_code") in {"shutdown_pending", "final_export_failed"}:
                            self._asr_diag.update(last_error="", last_error_at="", error_code="")
                marker = Path(audio_dir) / ".cloud-audio.json"
                removed = (cleanup_marked_cloud_audio(audio_dir, monitor_id) if marker.exists()
                           else cleanup_audio_files(audio_dir))
                _forget_cloud_audio_cleanup(monitor_id, audio_dir)
                self._asr_diag.update(audio_cleaned=True, audio_files_removed=removed)
            except Exception as exc:
                _remember_cloud_audio_cleanup(monitor_id, Path(audio_dir).parent.parent, audio_dir)
                self._asr_diag.update(audio_cleaned=False, audio_cleanup_error=str(exc)[:200])
                logger.warning(f"[ASR] 场次 {monitor_id} 音频清理失败: {exc}")
            finally:
                self._asr_diag["audio_cleanup_pending"] = False
                with registry.lock:
                    state = registry.finalized_states.get(monitor_id)
                    if state is not None:
                        state.update(asr_diag=self._asr_snapshot(), transcribe_status=self._transcribe_status,
                                     transcript_files=list(self._transcript_files))
                if log_path:
                    _close_log_handle(Path(log_path))
                _save_monitors()

        self._asr_diag["audio_cleanup_pending"] = True
        if any(worker.is_alive() for worker in workers):
            job = _retain_finalizing_work(monitor_id)
            def run_cleanup() -> None:
                try:
                    clean_after_workers()
                finally:
                    _release_finalizing_work(job)
            self._cleanup_thread = threading.Thread(target=run_cleanup,
                                                    name=f"audio-cleanup-{monitor_id}", daemon=True)
            try:
                self._cleanup_thread.start()
            except Exception:
                _release_finalizing_work(job)
                raise
        else:
            clean_after_workers()

    def _write_live_transcripts(self, monitor_id: str, log_path: str | Path | None,
                                engine: str, mode: str) -> None:
        from dy_live.transcript_writers import write_transcripts

        records = []
        if log_path and Path(log_path).exists():
            for source in _log_segments(Path(log_path)):
                with source.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if is_transcript_record(record):
                            record["start_offset"] = float(record["start_offset"])
                            records.append(record)
        records.sort(key=lambda record: record.get("start_offset", 0))
        if not self._audio_dir:
            return
        files = write_transcripts(str(Path(self._audio_dir).parent), records, {
            "room_name": self.live_id,
            "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "engine": engine,
            "mode": mode,
            "incomplete": self._asr_snapshot().get("incomplete") or self._asr_diag.get("drained") is False,
        })
        self._transcript_files = files
        _remember_transcript_files(monitor_id, files)
        self._log(f"[语音] 已生成文稿 {len(files)} 个")

    def _run_final_transcribe(self, monitor_id: str, log_path: str | Path | None = None) -> None:
        """停止拉流 → 等 pipeline 排空 → 精转 → 合并 → 生成文稿"""
        from services.asr.merger import TranscriptMerger
        with self._finalize_lock:
            if self._finalize_started:
                return
            self._finalize_started = True

        self._transcribe_status = "finalizing"
        logger.info(f"[ASR] 开始精转 (monitor: {monitor_id})")
        self._log("[语音] 开始精转（整段高精度转写）")
        self._audio_stop_event.set()

        try:
            drained = self._asr_diag.get("drained")
            if drained is None:
                drained = self._drain_transcription()
            if not drained:
                self._transcribe_status = "error"
                if self._cloud_audio_is_temporary():
                    self._write_live_transcripts(monitor_id, log_path, "cloud", "partial")
                return

            # 云端引擎只提供实时粗转，没有可复用的本地音频精转器。
            # 不再悄悄加载本地 Whisper，避免结果引擎与用户配置不一致。
            if self._asr_mode == "cloud" or self.asr_engine == "cloud":
                self._asr_diag["final_skipped_reason"] = "cloud_realtime_only"
                self._log("[语音] 当前为云端实时转写，跳过本地精转，保留实时结果")
                self._write_live_transcripts(monitor_id, log_path, "cloud", "realtime")
                self._transcribe_status = "error" if self._asr_snapshot().get("incomplete") else "done"
                return

            full_wav = AudioCapturer.finalize_full_wav(self._audio_dir) if self._audio_dir else ""
            if not full_wav or not os.path.exists(full_wav):
                logger.warning(f"[ASR] 完整录音不存在: {full_wav}")
                self._set_asr_error("完整录音不存在，精转跳过（未采集到音频）")
                self._transcribe_status = "error"
                return

            cfg = ASRConfig.from_env()
            if self.whisper_model_final:
                cfg.whisper_model_final = self.whisper_model_final
            if self._asr_mode == "sherpa" or self.asr_engine == "sherpa":
                from services.asr.providers.sherpa_onnx import SherpaOnnxEngine
                engine = SherpaOnnxEngine(cfg, precision="final")
                final_engine_label = "sherpa_final"
            else:
                engine = LocalWhisperEngine(cfg, precision="final")
                final_engine_label = "local_whisper_final"
            segments = list(engine.transcribe_file(full_wav, high_precision=True))
            logger.info(f"[ASR] 精转完成: {len(segments)} 段")

            resolved_log_path = Path(log_path) if log_path else None
            if resolved_log_path and resolved_log_path.exists():
                # 手动精转时监控仍在运行，日志句柄缓存持有文件导致 Windows 上
                # os.replace 失败（WinError 5）。先 flush+close 释放句柄，
                # 替换后后续写入由 _get_log_handle 自动重开（append 模式）。
                handle, path_lock = _get_log_handle(resolved_log_path)
                with path_lock:
                    # Keep the shared write lock while releasing Windows handles.
                    _detach_log_handle(resolved_log_path, handle)
                    rotated_segments = _log_segments(resolved_log_path)
                    result = TranscriptMerger.merge(
                        str(resolved_log_path), monitor_id, segments,
                        self._stream_start_wall or 0, engine_name=final_engine_label,
                        source_paths=rotated_segments,
                    )
                logger.info(f"[ASR] 合并结果: {result}")

            self._write_live_transcripts(monitor_id, resolved_log_path, final_engine_label, "final")
            self._transcribe_status = "done"
        except Exception as e:
            msg = f"精转失败: {str(e)[:120]}"
            logger.error(f"[ASR] {msg}")
            self._set_asr_error(msg)
            self._transcribe_status = "error"
        finally:
            self._cleanup_cloud_audio(monitor_id, log_path)
            # 精转可能原地改写 JSONL,因此在状态变为 done/error 前后都刷新
            # 同一份自动 CSV,确保下载结果与最终 JSONL 一致。该函数也支持
            # 已从 registry.monitors 移除的会话(使用 registry.finalized_states 中的路径)。
            try:
                export_path = export_monitor_logs(monitor_id)
                if export_path:
                    with registry.lock:
                        final_state = registry.finalized_states.get(monitor_id)
                        if final_state is not None:
                            final_state["export_path"] = str(export_path)
                            final_state["transcribe_status"] = self._transcribe_status
                            final_state["asr_diag"] = dict(self._asr_diag or {})
                            final_state["transcript_files"] = list(self._transcript_files or [])
                    logger.info(f"[monitor] 精转收尾导出完成: {export_path}")
            except Exception as exc:
                self._set_final_export_error(exc)
                logger.error(f"[monitor] 精转后导出失败({monitor_id}): {exc}")
            with registry.lock:
                final_state = registry.finalized_states.get(monitor_id)
                if final_state is not None:
                    final_state["transcribe_status"] = self._transcribe_status
                    final_state["asr_diag"] = dict(self._asr_diag or {})
                    final_state["transcript_files"] = list(self._transcript_files or [])
            _save_monitors()

    def _drain_transcription(self, audio_timeout: float = 20, pipeline_timeout: float = 30) -> bool:
        """Stop the producer before draining; record incomplete shutdown explicitly."""
        self._audio_stop_event.set()
        audio_thread = self._audio_thread
        if audio_thread and audio_thread.is_alive() and audio_thread is not threading.current_thread():
            audio_thread.join(timeout=audio_timeout)
        audio_alive = bool(audio_thread and audio_thread.is_alive())
        pipeline = self._pipeline
        if pipeline:
            if isinstance(pipeline, TranscriptionPipeline):
                budget = ASRConfig.from_env().cloud_shutdown_budget if self._cloud_audio_is_temporary() else None
                pipeline.stop(max_seconds=budget, producer_thread=audio_thread)
            else:
                pipeline.stop()
            pipeline.join(timeout=pipeline_timeout)
        pipeline_alive = bool(pipeline and pipeline.is_alive())
        pending = self._chunk_queue.qsize()
        drained = not audio_alive and not pipeline_alive and pending == 0
        self._asr_diag.update(drained=drained, pending_chunks=pending,
                              audio_still_running=audio_alive, asr_still_running=pipeline_alive)
        if not drained:
            self._set_asr_error("转写收尾超时，部分音频尚未处理，已保留当前结果")
            self._asr_diag["error_code"] = "shutdown_pending"
            self._transcribe_status = "error"
        return drained

    def _start_ws_loop(self):
        self._reconnect_attempts = 0
        room_info_failures = 0
        while not self._stop_requested:
            room_info_error: str | None = None
            try:
                room_info = self._load_live_room_info()
            except Exception as e:
                # 接口异常(cookie 失效/超时/解析失败)与「返回 None」统一进入宽限重试,不立即判定下播
                safe_err = (str(e)[:200] or type(e).__name__)
                self._log(f"房间信息接口异常: {safe_err}")
                room_info_error = safe_err
                room_info = None
            if room_info is None:
                if self._stop_requested:
                    return
                room_info_failures += 1
                if room_info_failures >= self.max_room_info_failures:
                    if getattr(self, "watch_id", ""):
                        # Only the watch probe may confirm broadcast completion.
                        self._chat_status = "retrying"
                        return
                    if room_info_error is not None:
                        # 接口/cookie 异常而非真下播:reason 标记为错误,便于与 offline 区分
                        self._log(f"房间信息连续 {self.max_room_info_failures} 次接口异常，停止监听")
                        _finalize_monitor(self._monitor_id or self.live_id, reason="room_info_error")
                    else:
                        self._log(f"房间信息连续 {self.max_room_info_failures} 次获取失败，判定直播结束")
                        if self._offline_callback and not self._stop_requested:
                            self._offline_callback()
                    return
                delay = min(30, room_info_failures * 2)
                self._log(f"房间信息为空，{delay} 秒后重试 ({room_info_failures}/{self.max_room_info_failures})")
                # W25:stop 时事件唤醒立即退出
                if self._stop_event.wait(delay):
                    return
                continue
            if self._stop_requested:
                return
            room_info_failures = 0
            self._should_reconnect = False
            room_id = room_info['room_id']
            user_id = room_info['user_id']
            self._log(f"监听直播间: {self.live_id}")
            self._log(f"直播标题: {room_info.get('room_title', '')}")
            self._log(f"直播状态: {room_info.get('room_status', '')}")
            params = Params()
            try:
                async def _fetch_detail(uid=str(user_id), rid=room_id):
                    async with DouyinAPI(self.auth_.cookie_str) as api:
                        return await api.fetch_webcast_detail(uid, rid, f"https://live.douyin.com/{self.live_id}")
                res = _run_async(_fetch_detail())  # P2-3:复用线程本地事件循环
                frame = Live_pb2.LiveResponse()
                frame.ParseFromString(res)
            except Exception as e:
                # webcast detail 接口异常(cookie 失效/超时/解析失败):计入重连计数,
                # 不直接 finalize,避免瞬时抖动零重试杀死监控
                safe_err = (str(e)[:200] or type(e).__name__)
                self._log(f"webcast detail 获取异常: {safe_err}")
                self._reconnect_attempts += 1
                if self._reconnect_attempts > self.max_reconnects:
                    action = "稍后继续重连弹幕" if getattr(self, "watch_id", "") else "停止监听"
                    self._log(f"webcast detail 连续失败 {self.max_reconnects} 次，{action}")
                    if not getattr(self, "watch_id", ""):
                        _finalize_monitor(self._monitor_id or self.live_id, reason="detail_fetch_exhausted")
                    return
                delay = min(30, self._reconnect_attempts * 2)
                self._log(f"{delay} 秒后重试 ({self._reconnect_attempts}/{self.max_reconnects})")
                # W25:stop 时事件唤醒立即退出
                if self._stop_event.wait(delay):
                    return
                continue
            if self._stop_requested:
                return
            (params
             .add_param('app_name', 'douyin_web')
             .add_param('version_code', '180800')
             .add_param('webcast_sdk_version', '1.0.15')
             .add_param('update_version_code', '1.0.15')
             .add_param('compress', 'gzip')
             .add_param('device_platform', 'web')
             .add_param('cookie_enabled', 'true')
             .add_param('screen_width', '1707')
             .add_param('screen_height', '960')
             .add_param('browser_language', 'zh-CN')
             .add_param('browser_platform', 'Win32')
             .add_param('browser_name', 'Mozilla')
             .add_param('browser_version',
                        WEB_FINGERPRINT["user_agent"].split('Mozilla/')[-1])
             .add_param('browser_online', 'true')
             .add_param('tz_name', 'Etc/GMT-8')
             .add_param('cursor', str(frame.cursor))
             .add_param('internal_ext', frame.internalExt)
             .add_param('host', 'https://live.douyin.com')
             .add_param('aid', '6383')
             .add_param('live_id', '1')
             .add_param('did_rule', '3')
             .add_param('endpoint', 'live_pc')
             .add_param('support_wrds', '1')
             .add_param('user_unique_id', str(user_id))
             .add_param('im_path', '/webcast/im/fetch/')
             .add_param('identity', 'audience')
             .add_param('need_persist_msg_count', '15')
             .add_param('insert_task_id', '')
             .add_param('live_reason', '')
             .add_param('room_id', room_id)
             .add_param('heartbeatDuration', '0')
             .add_param('signature', generate_signature(room_id, user_id))
             )
            # 启动心跳线程(P0-4:失联判定依据,独立于 viewer 采样)
            if not self._heartbeat_thread_started:
                self._heartbeat_thread_started = True
                heartbeat_t = threading.Thread(target=self._heartbeat_sampler, daemon=True)
                heartbeat_t.start()

            # 启动观看人数采样线程
            if self.enable_viewer and not self._viewer_thread_started:
                self._viewer_thread_started = True
                viewer_t = threading.Thread(target=self._viewer_sampler, daemon=True)
                viewer_t.start()

            # 启动录制线程
            if self.enable_record and not self._record_thread_started:
                self._record_thread_started = True
                record_t = threading.Thread(
                    target=self._recorder,
                    args=(self._monitor_id or self.live_id,),
                    daemon=True
                )
                record_t.start()

            # 启动语音转写
            if self.enable_transcribe and not self._audio_thread_started and not getattr(self, "watch_id", ""):
                # W21:与录制目录共用 _resolve_record_dir（空值回退/拒 UNC/沙箱限制）
                self._audio_dir = self._audio_dir_path()
                os.makedirs(self._audio_dir, exist_ok=True)
                self._transcribe_status = "capturing"
                if not self._start_pipeline():
                    self._log("语音转写管线启动失败，停止监听")
                    _finalize_monitor(self._monitor_id or self.live_id, reason="pipeline_start_failed")
                    return
                if self._cloud_audio_is_temporary():
                    mark_cloud_audio(self._audio_dir, self._monitor_id)
                _save_monitors()
                self._audio_thread_started = True
                self._audio_thread = threading.Thread(
                    target=self._audio_capture,
                    args=(self._monitor_id,),
                    daemon=True,
                )
                self._audio_thread.start()

            wss_url = f"wss://webcast100-ws-web-hl.douyin.com/webcast/im/push/v2/?{urlencode(params.get())}"
            self.ws = WebSocketApp(
                url=wss_url,
                header={
                    'Pragma': 'no-cache',
                    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6',
                    'User-Agent': WEB_FINGERPRINT["user_agent"],
                    'Upgrade': 'websocket',
                    'Cache-Control': 'no-cache',
                    'Connection': 'Upgrade',
                },
                cookie=self.auth_.cookie_str,
                on_message=self.on_message,
                on_error=self.on_error,
                on_close=self.on_close,
                on_open=self.on_open
            )
            if self._stop_requested:
                self.ws.close()
                return
            try:
                self.ws.run_forever(origin='https://live.douyin.com')
            except KeyboardInterrupt:
                self.stop()
                raise
            except Exception as e:
                self._log(f'[错误] 连接异常: {e}')
                self._should_reconnect = True
                if self.ws:
                    self.ws.close()
            # websocket-client 在少数正常返回路径不会调用 on_close。把
            # 这个返回标记成终态，外层 finally 才能执行统一收尾。
            if (
                not self._should_reconnect
                and not self._stop_requested
                and self._ws_exit_reason == "ws_exit"
            ):
                self._ws_exit_reason = "ws_return"
            if not self._should_reconnect or self._stop_requested:
                return
            self._reconnect_attempts += 1
            if self._reconnect_attempts > self.max_reconnects:
                action = "稍后继续重连弹幕" if getattr(self, "watch_id", "") else "停止监听"
                self._log(f"直播连接已重试 {self.max_reconnects} 次，{action}")
                if not getattr(self, "watch_id", ""):
                    _finalize_monitor(self._monitor_id or self.live_id, reason="reconnect_exhausted")
                return
            delay = min(30, self._reconnect_attempts * 2)
            self._log(f"直播连接断开，{delay} 秒后重连 ({self._reconnect_attempts}/{self.max_reconnects})")
            # W25:stop 时事件唤醒立即退出
            if self._stop_event.wait(delay):
                return

    def _start_watch_audio(self) -> bool:
        """Start/recover voice without resetting chunk indices or touching live workers."""
        with self._voice_start_lock:
            if self._stop_requested or self._stop_event.is_set() or self._asr_diag.get("fatal_error"):
                return False
            if self._audio_thread is not None and self._audio_thread.is_alive():
                return True
            pipeline = self._pipeline
            if pipeline is not None and pipeline.is_alive() and pipeline._stop_event.is_set():
                # Its tail still owns the queue and temporary audio.
                return False
            self._audio_dir = self._audio_dir_path()
            os.makedirs(self._audio_dir, exist_ok=True)
            if self._stream_start_wall is None:
                self._stream_start_wall = time.time()
            if not self._start_pipeline():
                # An unavailable engine/configuration needs user intervention;
                # the chat child remains active for this broadcast.
                self._asr_diag["fatal_error"] = True
                return False
            if self._cloud_audio_is_temporary():
                mark_cloud_audio(self._audio_dir, self._monitor_id)
            if self._audio_thread_started:
                resumed_offset = max(self._audio_stream_elapsed, time.time() - self._stream_start_wall)
                gap = resumed_offset - self._audio_stream_elapsed
                if gap > 1:
                    self._asr_diag["incomplete"] = True
                    missing = self._asr_diag.setdefault("missing_ranges", [])
                    missing.append({"index": self._audio_chunk_index,
                                    "start_offset": self._audio_stream_elapsed,
                                    "duration": gap, "reason": "capture_gap"})
                    del missing[:-20]
                self._audio_stream_elapsed = resumed_offset
                self._asr_diag["restarts"] = self._asr_diag.get("restarts", 0) + 1
            self._audio_stop_event.clear()
            self._audio_thread_started = True
            self._transcribe_status = "transcribing"
            self._audio_thread = threading.Thread(target=self._audio_capture,
                args=(self._monitor_id,), name=f"audio-{self._monitor_id}", daemon=True)
            self._audio_thread.start()
            _save_monitors()
            return True

    def _watch_chat_loop(self) -> None:
        """Reconnect chat independently; a transport close is not a broadcast end."""
        try:
            while not self._stop_requested:
                self._chat_status = "starting"
                try:
                    self._start_ws_loop()
                except Exception as exc:
                    self._log(f"[弹幕] 连接异常，将继续重试: {str(exc)[:160]}")
                if self._stop_requested:
                    break
                self._chat_status = "retrying"
                if self._stop_event.wait(60):
                    break
        finally:
            self._chat_status = "stopped"

    def start_watch_session(self) -> None:
        """Own a broadcast while chat and voice recover independently."""
        monitor_id = self._monitor_id or self.live_id
        try:
            if not self._heartbeat_thread_started:
                self._heartbeat_thread_started = True
                threading.Thread(target=self._heartbeat_sampler, daemon=True).start()
            self._chat_thread = threading.Thread(target=self._watch_chat_loop,
                name=f"chat-{monitor_id}", daemon=True)
            self._chat_thread.start()
            self._session_starting = False
            while not self._stop_requested:
                if self.enable_transcribe and not self._asr_diag.get("fatal_error"):
                    try:
                        self._start_watch_audio()
                    except Exception as exc:
                        self._transcribe_status = "error"
                        self._set_asr_error(f"语音启动失败，将继续重试: {str(exc)[:160]}")
                if self._stop_event.wait(60):
                    break
        finally:
            self.stop()
            with registry.lock:
                still_active = monitor_id in registry.monitors
            if still_active:
                _finalize_monitor(monitor_id, reason="watch_session_exit")

    def start_ws(self):
        """Run the websocket loop and always finalize an active monitor on exit.

        ``websocket-client`` can return from ``run_forever`` without invoking
        the application's offline callback (notably on a normal close).  The
        wrapper makes every return path converge on the same idempotent
        finalizer while keeping reconnect/fatal handling in the loop itself.
        """
        monitor_id = self._monitor_id or self.live_id
        try:
            return self._start_ws_loop()
        finally:
            with registry.lock:
                still_active = monitor_id in registry.monitors
            if still_active:
                _finalize_monitor(monitor_id, reason=self._ws_exit_reason or "ws_exit")


# ——————————————————————————————————————————
# Monitor management (for Web UI)
# ——————————————————————————————————————————

# 监控生命周期状态（monitors/draining/finalizing_jobs/finalized_states 等）
# 由 dy_live.monitor_registry 唯一持有，测试也在该模块隔离。
from dy_live import monitor_registry as registry

# A held or awaited lock stays alive; unused history locks disappear automatically.
_export_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_export_locks_guard = threading.Lock()

# 状态写入健康度与并发配额由 dy_live.monitor_lifecycle / monitor_registry 持有


# —— 日志留存配置（可用环境变量覆盖，便于测试与部署调整）；轮转配置见 dy_live.log_store ——
_LOG_RETENTION_DAYS = int(os.environ.get("DOUYIN_LIVE_LOG_RETENTION_DAYS", "30"))
_RETENTION_AUDIT_PATH = None  # 延迟到 registry.logs_dir 可用后初始化


def _retention_audit_path() -> Path:
    global _RETENTION_AUDIT_PATH
    if _RETENTION_AUDIT_PATH is None:
        _RETENTION_AUDIT_PATH = registry.logs_dir / "retention_audit.log"
    return _RETENTION_AUDIT_PATH


def _monitor_write_state(info: dict) -> tuple[threading.Condition, dict]:
    """Return the per-monitor write barrier, lazily for older/test entries."""
    with registry.lock:
        lock = info.get("_write_lock")
        if lock is None:
            lock = threading.Lock()
            info["_write_lock"] = lock
        condition = info.get("_write_condition")
        if condition is None:
            condition = threading.Condition(lock)
            info["_write_condition"] = condition
        info.setdefault("_active_writers", 0)
        info.setdefault("_finalizing", False)
    return condition, info


def _acquire_monitor_write(monitor_id: str, *, transcript: bool = False) -> tuple[threading.Condition, dict] | None:
    """Enter a monitor's write section, or reject writes after sealing."""
    with registry.lock:
        info = registry.monitors.get(monitor_id) or (registry.draining.get(monitor_id) if transcript else None)
    if info is None:
        return None
    condition, info = _monitor_write_state(info)
    with condition:
        if info.get("_finalizing") and not (transcript and info.get("_accept_transcript")):
            return None
        info["_active_writers"] = int(info.get("_active_writers", 0)) + 1
    return condition, info


def _release_monitor_write(condition: threading.Condition, info: dict) -> None:
    with condition:
        info["_active_writers"] = max(0, int(info.get("_active_writers", 0)) - 1)
        if info["_active_writers"] == 0:
            condition.notify_all()


def _store_monitor_record(monitor_id: str, log_path: Path, log_buffer: list[dict], record: dict) -> bool:
    """Persist and buffer one record while honoring the stop/write barrier."""
    state = _acquire_monitor_write(monitor_id, transcript=is_transcript_record(record))
    if state is None:
        return False
    condition, info = state
    persisted = True
    try:
        try:
            _append_log_record(log_path, record)
        except (OSError, ValueError) as exc:
            print(f"[monitor] failed to persist log for {monitor_id}: {exc}", file=sys.stderr)
            persisted = False
        with registry.lock:
            # Finalize waits for this section, so this buffer append is also
            # ordered before the CSV/export snapshot.
            log_buffer.append(record)
            if len(log_buffer) > 500:
                del log_buffer[:100]
        return persisted
    finally:
        _release_monitor_write(condition, info)


def _seal_monitor_writes(info: dict) -> None:
    """Reject new records and wait until existing writers have drained."""
    condition, info = _monitor_write_state(info)
    with condition:
        info["_finalizing"] = True
        while info.get("_active_writers", 0):
            condition.wait(timeout=1.0)


def _cleanup_orphan_csv_exports() -> list[str]:
    """Remove known abandoned CSV temporaries while protecting running exports."""
    exports_dir = registry.logs_dir / "exports"
    removed = []
    try:
        if any(not path.is_dir() or is_link_or_reparse(path) for path in (registry.logs_dir, exports_dir)):
            return removed
        # Export callers retain their shared lock before creating a temporary.
        # Keep the guard through deletion so a new export cannot race this scan.
        with _export_locks_guard:
            active_ids = {re.sub(r"[^A-Za-z0-9_-]", "_", mid).strip("_") or "session"
                          for mid in _export_locks}
            active_ids |= {mid[:8] for mid in active_ids}  # Legacy temporaries used short IDs.
            for path in exports_dir.glob(".*.tmp"):
                match = (re.fullmatch(r"\.live-export_([A-Za-z0-9_-]+)-[a-z0-9_]{8}\.tmp", path.name) or
                         re.fullmatch(r"\.[A-Za-z0-9_-]+_\d{8}_([A-Za-z0-9_-]{1,8})-[a-z0-9_]{8}\.tmp", path.name))
                if not match or match.group(1) in active_ids:
                    continue
                try:
                    if path.is_file() and not is_link_or_reparse(path):
                        path.unlink()
                        removed.append(path.name)
                except OSError as exc:
                    logger.warning(f"[monitor] CSV 临时文件回收失败({path.name}): {exc}")
    except OSError as exc:
        logger.warning(f"[monitor] 无法扫描 CSV 临时文件: {exc}")
    return removed


def cleanup_expired_logs(retention_days: int | None = None) -> int:
    """P1-5:清理超过留存期限的日志/归档段/导出 CSV,写审计日志。

    - 范围:`datas/live_logs/` 下 `*.jsonl` 与 `*.jsonl.<时间戳>` 归档段,
      以及 `exports/` 下 `*.csv`;已知且无活动导出的 CSV 临时文件直接回收。
      孤儿 JSONL(P0-1 清理出的无主文件)由
      其旧 mtime 自然落入本策略,统一回收,不在 P0-1 删除。
    - 判定:文件 mtime 距今超过 retention_days(默认 30,环境变量
      ``DOUYIN_LIVE_LOG_RETENTION_DAYS`` 可覆盖)即删除。
    - 审计:每次删除追加一行到 ``retention_audit.log``(JSONL)。
    返回删除文件数。
    """
    import datetime
    import json

    retention_days = int(retention_days if retention_days is not None else _LOG_RETENTION_DAYS)
    cutoff = time.time() - retention_days * 86400
    removed = _cleanup_orphan_csv_exports()

    def _consider(path: Path) -> None:
        try:
            # F2:跳过当前仍被句柄缓存引用的文件(活跃监控正在写入),
            # 防止 POSIX 下 unlink 后句柄继续写孤儿 inode 造成静默丢数据
            if _log_handle_open(path):
                return
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path.name)
        except OSError:
            pass

    if registry.logs_dir.is_dir():
        for pattern in ("*.jsonl", "*.jsonl.*", "*.meta.json"):
            for path in registry.logs_dir.glob(pattern):
                _consider(path)
        exports_dir = registry.logs_dir / "exports"
        if exports_dir.is_dir():
            for path in exports_dir.glob("*.csv"):
                _consider(path)
        # F4:审计日志自身也按留存期限清理,防止无界增长(被 glob 豁免,故显式处理)
        audit_path = _retention_audit_path()
        if audit_path.is_file():
            try:
                if audit_path.stat().st_mtime < cutoff:
                    audit_path.unlink()
                    removed.append(audit_path.name)
            except OSError:
                pass

    if removed:
        audit_path = _retention_audit_path()
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        with audit_path.open("a", encoding="utf-8") as fh:
            for name in sorted(removed):
                fh.write(json.dumps({
                    "timestamp": now,
                    "action": "retention_cleanup",
                    "retention_days": retention_days,
                    "removed": name,
                }, ensure_ascii=False) + "\n")
        logger.info(f"[retention] cleaned {len(removed)} log/export file(s)")
    return len(removed)




def get_live_export_filename(monitor_id: str | None = None, content_type: str = "直播日志",
                             fmt: str = "csv", export_date: str | None = None) -> str:
    """Shared chronological filename for live downloads and automatic CSV exports."""
    if not monitor_id:
        started = (datetime.datetime.strptime(export_date, "%Y%m%d") if export_date else
                   datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))))
        return f"{started.strftime('%Y-%m-%d_%H-%M-%S')}_全部直播_{content_type}.{fmt}"

    with registry.lock:
        info = dict(registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id) or {})
    paths = [Path(info["log_path"])] if info.get("log_path") else _resolve_history_paths(monitor_id)
    main = paths[0].with_name(paths[0].name.split(".jsonl", 1)[0] + ".jsonl") if paths else None
    room = str(info.get("live_id") or info.get("room_name") or "")
    if not room and main:
        room = main.stem[len("live_"):].rpartition("_")[0]
    meta = _read_session_meta(monitor_id, room)
    first_ts = meta.get("captured_at") or meta.get("started_at")
    if not first_ts and main:
        first_ts = _first_record_timestamp(_log_segments(main))
    started = _parse_live_start(first_ts or info.get("started_at"))
    time_label = started.strftime("%Y-%m-%d_%H-%M-%S") if started else "未知时间"
    nickname = safe_component(meta.get("anchor_nickname") or meta.get("anchor_display_id") or room or monitor_id, fallback="未知主播", max_length=60)
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(monitor_id)).strip("_") or "session"
    return f"{time_label}_{nickname}_{content_type}_{safe_id}.{fmt}"


def get_log_export_filename(monitor_id: str | None = None, export_date: str | None = None) -> str:
    return get_live_export_filename(monitor_id, export_date=export_date)




def live_log_csv_row(record: dict, session_meta: dict | None = None) -> list[str]:
    fields = normalize_log_record(record)
    meta = session_meta or _read_session_meta(fields["monitor_id"], fields["room_name"])
    return [
        _safe_csv_cell(fields["timestamp"]),
        _safe_csv_cell(fields["monitor_id"]),
        _safe_csv_cell(fields["room_name"]),
        _safe_csv_cell(meta.get("anchor_nickname", "")),
        _safe_csv_cell(meta.get("anchor_user_id", "")),
        _safe_csv_cell(meta.get("anchor_display_id", "")),
        _safe_csv_cell(meta.get("anchor_sec_uid", "")),
        _safe_csv_cell(meta.get("room_title_latest") or meta.get("room_title_at_start", "")),
        _safe_csv_cell(fields.get("viewer_nickname", "")),
        _safe_csv_cell(fields.get("viewer_user_id", "")),
        _safe_csv_cell(fields.get("viewer_display_id", "")),
        _safe_csv_cell(fields.get("viewer_sec_uid", "")),
        _safe_csv_cell(fields["message_time"]),
        _safe_csv_cell(fields["message_action"]),
        _safe_csv_cell(fields["message_content"]),
        _safe_csv_cell(fields.get("event_type", "")),
        _safe_csv_cell(fields.get("message_id", "")),
        _safe_csv_cell(fields.get("product_title", "")),
        _safe_csv_cell(fields.get("product_price_string", "")),
        _safe_csv_cell(fields.get("product_shop_name", "")),
        _safe_csv_cell(fields.get("product_shop_url", "")),
        _safe_csv_cell(fields.get("product_image_url", "")),
        _safe_csv_cell(fields.get("schema_version", "")),
    ]




def export_monitor_logs(monitor_id: str, export_date: str | None = None) -> Path | None:
    """Save one monitor's complete durable log to its automatic CSV export."""
    import csv

    with registry.lock:
        info = registry.monitors.get(monitor_id) or registry.finalized_states.get(monitor_id)
        if not info or not info.get("log_path"):
            return None
    # Every running or waiting export retains a strong reference to this lock.
    with _export_locks_guard:
        export_lock = _export_locks.setdefault(monitor_id, threading.Lock())
    with export_lock:
        export_dir = registry.logs_dir / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        destination = export_dir / get_log_export_filename(monitor_id, export_date=export_date)
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", monitor_id).strip("_") or "session"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                    dir=export_dir, prefix=f".live-export_{safe_id}-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                writer = csv.writer(handle, lineterminator="\n")
                writer.writerow(LIVE_LOG_CSV_HEADERS)
                session_meta = _read_session_meta(monitor_id)
                for record in iter_persisted_monitor_logs(monitor_id=monitor_id):
                    writer.writerow(live_log_csv_row(record, session_meta))
            temporary.replace(destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return destination


if __name__ == '__main__':

    common_util.load_env()

    args = parse_args()

    live_id = args.live_input

    if not live_id:

        live_id = input("请输入直播间链接或房号: ").strip()

    live = DouyinLive(live_id, common_util.dy_live_auth)

    live.start_ws()

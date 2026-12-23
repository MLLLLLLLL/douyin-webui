
from __future__ import annotations

import asyncio

import ipaddress

import re

import socket

from datetime import datetime

from typing import Any

from urllib.parse import unquote, urljoin, urlsplit

from douyin_get.core.http_security import request_get

from services.collect.api import DouyinAPI
from services.collect.security import validate_sec_uid
from utils.douyin_fields import gender_text


_DOUYIN_HOSTS = frozenset({
    "douyin.com",
    "www.douyin.com",
    "v.douyin.com",
    "live.douyin.com",
    "iesdouyin.com",
    "www.iesdouyin.com",
})
_SHORT_URL_HOST = "v.douyin.com"
_MAX_SHORT_URL_REDIRECTS = 5

class CurrentBridge:

    @staticmethod

    def extract_candidate_url(raw_target: str) -> str:

        value = (raw_target or "").strip()

        if not value:

            return ""

        direct_url = re.search(r"(https?://[^\s]+)", value, re.IGNORECASE)

        if direct_url:

            return direct_url.group(1).rstrip("，。；;）)]>")

        return value

    @classmethod

    def resolve_short_url(cls, raw_target: str) -> str:

        value = cls.extract_candidate_url(raw_target)

        value = unquote(value)

        parsed = urlsplit(value)

        if not parsed.scheme or not parsed.hostname:

            return value

        host = parsed.hostname.lower()

        if parsed.scheme.lower() != "https" or host not in _DOUYIN_HOSTS:

            raise ValueError("Only HTTPS Douyin URLs are allowed")

        if host != _SHORT_URL_HOST:

            return value

        try:

            current = value

            for _ in range(_MAX_SHORT_URL_REDIRECTS + 1):

                current_parsed = urlsplit(current)

                current_host = (current_parsed.hostname or "").lower()

                cls._validate_short_url_target(current_parsed.scheme, current_host)

                response = request_get(current, allow_redirects=False, timeout=15)

                if response.is_redirect or response.is_permanent_redirect:

                    location = response.headers.get("Location")

                    if not location:

                        raise ValueError("Short URL redirect is missing a Location header")

                    current = urljoin(current, location)

                    continue

                return response.url or current

            raise ValueError("Short URL exceeded redirect limit")

        except ValueError:

            raise

        except Exception as exc:

            raise ValueError("Unable to safely resolve Douyin short URL") from exc

    @staticmethod

    def _validate_short_url_target(scheme: str, host: str) -> None:

        if scheme.lower() != "https" or host not in _DOUYIN_HOSTS:

            raise ValueError("Short URL redirect left the allowed Douyin domains")

        try:

            addresses = {item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}

        except OSError as exc:

            raise ValueError("Unable to resolve short URL host") from exc

        if not addresses:

            raise ValueError("Short URL host has no addresses")

        for address in addresses:

            if not ipaddress.ip_address(address).is_global:

                raise ValueError("Short URL host resolves to a non-public address")

    @classmethod

    def normalize_target(cls, raw_target: str) -> dict[str, Any]:

        value = cls.resolve_short_url(raw_target)

        if not value:

            raise ValueError("目标不能为空")

        sec_uid_query = re.search(r"[?&]sec_uid=([^&]+)", value, re.IGNORECASE)

        if sec_uid_query:

            sec_uid = validate_sec_uid(sec_uid_query.group(1))

            return {

                "target_type": "user",

                "source_target": f"https://www.douyin.com/user/{sec_uid}",

                "sec_uid": sec_uid,

                "aweme_id": None,

            }

        share_user_match = re.search(r"iesdouyin\.com/share/user/([^/?]+)", value, re.IGNORECASE)

        if share_user_match:

            sec_uid = validate_sec_uid(share_user_match.group(1))

            return {

                "target_type": "user",

                "source_target": f"https://www.douyin.com/user/{sec_uid}",

                "sec_uid": sec_uid,

                "aweme_id": None,

            }

        user_match = re.search(r"douyin\.com/user/([^/?]+)", value, re.IGNORECASE)

        if user_match:

            return {

                "target_type": "user",

                "source_target": f"https://www.douyin.com/user/{validate_sec_uid(user_match.group(1))}",

                "sec_uid": validate_sec_uid(user_match.group(1)),

                "aweme_id": None,

            }

        work_match = re.search(r"douyin\.com/(?:video|note)/(\d+)", value, re.IGNORECASE)

        if work_match:

            return {

                "target_type": "work",

                "source_target": value,

                "sec_uid": None,

                "aweme_id": work_match.group(1),

            }

        root_live_match = re.search(r"douyin\.com/root/live/(\d+)", value, re.IGNORECASE)

        if root_live_match:

            return {

                "target_type": "work",

                "source_target": value,

                "sec_uid": None,

                "aweme_id": root_live_match.group(1),

            }

        modal_match = re.search(r"modal_id=(\d+)", value, re.IGNORECASE)

        if modal_match:

            return {

                "target_type": "work",

                "source_target": value,

                "sec_uid": None,

                "aweme_id": modal_match.group(1),

            }

        if value.startswith("MS4w"):

            return {

                "target_type": "user",

                "source_target": value,

                "sec_uid": validate_sec_uid(value),

                "aweme_id": None,

            }

        if value.isdigit():

            return {

                "target_type": "work",

                "source_target": value,

                "sec_uid": None,

                "aweme_id": value,

            }

        raise ValueError(f"无法识别 target: {raw_target}")

    @classmethod

    def normalize_user_url(cls, raw_target: str) -> str:

        result = cls.normalize_target(raw_target)

        if result["target_type"] != "user":

            raise ValueError(f"无法识别用户主页链接: {raw_target}")

        return result["source_target"]

    @classmethod

    async def resolve_target(cls, raw_target: str, cookie: str) -> dict[str, Any]:


        # W9: normalize_target 内部含同步 request_get（最长 15s）与 DNS 解析，
        # 在 async 上下文中用 to_thread 包裹避免阻塞事件循环
        base = await asyncio.to_thread(cls.normalize_target, raw_target)

        if base["target_type"] == "user":

            return base

        aweme_id = base["aweme_id"]

        work_url = base["source_target"]

        if work_url.isdigit():

            work_url = f"https://www.douyin.com/video/{work_url}"

        async with DouyinAPI(cookie) as api:

            # 从 URL 中提取 aweme_id（W10: 兼容 note 链接）

            match = re.search(r'/(?:video|note)/(\d+)', work_url)

            if not match:

                raise ValueError(f"无法从链接提取作品ID: {work_url}")

            detail_aweme_id = match.group(1)

            res = await api.fetch_work_detail(detail_aweme_id)

        detail = res.get("aweme_detail", {})

        author = detail.get("author", {})

        resolved = {

            "target_type": "work",

            "source_target": raw_target,

            "sec_uid": validate_sec_uid(author.get("sec_uid")),

            "nickname": author.get("nickname", ""),

            "user_unique_id": author.get("unique_id", ""),

            "aweme_id": detail.get("aweme_id", aweme_id),

            "video_timestamp": detail.get("create_time", 0),

        }

        if not resolved.get("sec_uid"):

            raise ValueError(f"无法从作品链接解析 sec_uid: {raw_target}")

        return resolved

    @classmethod

    async def fetch_work_info(cls, work_url: str, cookie: str) -> dict[str, Any]:

        """按作品链接取详情并归一为 work_info；数据不可用时抛 ValueError。

        单作品元数据获取原先只存在于 CLI 的 ``main.Data_Spider.spider_work``，
        转写工作流因此反向依赖根模块。归位到采集域后，CLI 与工作流共用同一实现。
        """

        from utils.data_util import handle_work_info

        match = re.search(r"/video/(\d+)", work_url)

        aweme_id = match.group(1) if match else work_url.split("/")[-1].split("?")[0]

        async with DouyinAPI(cookie) as api:

            res = await api.fetch_work_detail(aweme_id)

        res = res or {}

        detail = res.get("aweme_detail")

        if detail is None:

            filter_reason = (res.get("filter_detail") or {}).get("filter_reason", "")

            status_code = res.get("status_code", -1)

            raise ValueError(f"作品 {aweme_id} 数据不可用 (status_code={status_code}, filter_reason={filter_reason})")

        return handle_work_info(detail)

    @classmethod

    async def fetch_user_profile(cls, sec_uid: str, cookie: str, source_target: str | None = None) -> dict[str, Any]:

        user_url = f"https://www.douyin.com/user/{sec_uid}"

        async with DouyinAPI(cookie) as api:

            res = await api.fetch_user_profile(sec_uid)

        user = res.get("user", {})

        avatar_thumb = user.get("avatar_thumb", {}) or {}

        avatar_list = avatar_thumb.get("url_list", []) or []

        return {

            "sec_uid": sec_uid,

            "nickname": user.get("nickname", ""),

            "user_unique_id": user.get("unique_id", ""),

            "signature": user.get("signature", ""),

            "following_count": user.get("following_count", 0),

            "follower_count": user.get("follower_count", 0),

            "total_favorited": user.get("total_favorited", 0),

            "aweme_count": user.get("aweme_count", 0),

            "user_age": user.get("user_age", 0),

            "gender": gender_text(user.get("gender")),

            "avatar": next((url for url in avatar_list if isinstance(url, str) and url.strip()), ""),

            "ip_location": user.get("ip_location", ""),

            "source_target": source_target or user_url,

            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),

        }

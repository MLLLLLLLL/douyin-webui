

import httpx

import execjs

import json

import random

import re

import os

from typing import Dict, Optional, Tuple

from bootstrap import ensure_src_path

from services.collect.logger import logger

from utils.dy_util import trans_cookies
from douyin_get.douyin.stream_urls import extract_stream_urls

ensure_src_path()

from douyin_get.douyin.request_prep import BATCH_WEB_HEADERS, COMMON_WEB_PARAMS, build_query

from douyin_get.douyin.web_client import DouyinWebRequestClient


def _api_status_code(data: object) -> Optional[int]:
    """从接口 JSON 中提取业务 status_code。

    缺失或显式 null 返回 None（视为无业务状态）；存在但无法转成整数时返回 -1，
    交给调用方按业务错误处理，避免 ``status_code="abc"`` 被误判为成功。
    """
    if not isinstance(data, dict) or "status_code" not in data:
        return None
    raw = data.get("status_code")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


class CollectApiError(RuntimeError):
    """抖音接口返回业务错误（status_code != 0）或请求失败（HTTP/网络/解析）。

    继承 RuntimeError：VideoService.fetch 原以 RuntimeError 报告"重试耗尽"，
    上层既有 except RuntimeError 逻辑不受影响；status_code/status_msg 供调用方
    判断是否为登录态/风控问题。
    """

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 status_msg: str = "", endpoint: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.status_msg = status_msg
        self.endpoint = endpoint

    @classmethod
    def from_response(cls, data: object, *, endpoint: str = "", context: str = "") -> "CollectApiError":
        """由 _request 返回的错误字典构造异常（保留 status_code/status_msg）。"""
        if isinstance(data, dict):
            status_msg = str(data.get("status_msg") or "")
            detail = str(data.get("error") or "")
        else:
            status_msg = ""
            detail = f"响应格式异常: {type(data).__name__}"
        prefix = f"{context}：" if context else ""
        return cls(
            f"{prefix}{detail or '接口未返回有效数据'}",
            status_code=_api_status_code(data),
            status_msg=status_msg,
            endpoint=endpoint,
        )


def _extract_escaped_object(script_text: str, key: str) -> Dict:
    """Extract one JSON object embedded in the escaped live-page payload."""
    marker = f'\\"{key}\\":'
    start = script_text.find(marker)
    if start < 0:
        return {}
    brace = script_text.find("{", start + len(marker))
    if brace < 0:
        return {}
    depth = 0
    for index in range(brace, len(script_text)):
        char = script_text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                raw = script_text[brace:index + 1]
                try:
                    parsed = json.loads(raw.replace('\\"', '"').replace('\\\\', '\\'))
                except (json.JSONDecodeError, ValueError):
                    return {}
                return parsed if isinstance(parsed, dict) else {}
    return {}


def _live_anchor_identity(script_text: str) -> Dict[str, str]:
    """Return presenter identity fields when the live-page payload exposes them."""
    anchor = _extract_escaped_object(script_text, "anchor")
    return {
        "anchor_nickname": str(anchor.get("nickname") or ""),
        "anchor_user_id": str(anchor.get("id_str") or anchor.get("id") or ""),
        "anchor_display_id": str(anchor.get("display_id") or anchor.get("unique_id") or ""),
        "anchor_sec_uid": str(anchor.get("sec_uid") or ""),
    }


class DouyinAPI:

    HOST = 'https://www.douyin.com'

    COMMON_PARAMS = COMMON_WEB_PARAMS

    COMMON_HEADERS = BATCH_WEB_HEADERS

    def __init__(self, cookie: str = ""):

        self.cookie = cookie or ""

        self._sign_js = None

        self._cookie_dict = {}

        self._request_client = DouyinWebRequestClient(timeout=60.0, connect_timeout=30.0)

        self.last_error: str = ""

        self._load_sign_js()

        self._parse_cookie()

    async def _get_client(self) -> httpx.AsyncClient:

        return await self._request_client.get_client()

    async def close(self):

        await self._request_client.close()

    async def __aenter__(self):

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):

        await self.close()

        return False

    def _load_sign_js(self):

        js_path = os.path.join(os.path.dirname(__file__), 'douyin.js')

        if not os.path.exists(js_path):
            logger.warning(f"签名JS文件不存在: {js_path}")
            return

        try:
            from services.collect.js_signer import get_shared_signer

            self._sign_js = get_shared_signer(js_path)
            logger.debug("签名JS加载成功（常驻 Node）")
            return
        except Exception as e:
            logger.warning(f"常驻签名进程不可用，回退 execjs: {e}")

        try:
            with open(js_path, 'r', encoding='utf-8') as f:
                self._sign_js = execjs.compile(f.read())
            logger.debug("签名JS加载成功（execjs 回退）")
        except (OSError, execjs.Error) as e:
            logger.warning(f"签名JS加载失败: {e}")

    def _parse_cookie(self):

        if not self.cookie:

            return

        try:

            self._cookie_dict = trans_cookies(self.cookie)

        except (ValueError, KeyError) as e:

            logger.warning(f"Cookie解析失败: {e}")

    def _get_ms_token(self, length: int = 120) -> str:

        chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789='

        return ''.join(random.choice(chars) for _ in range(length))

    async def _prepare_params(self, params: Dict, headers: Dict) -> Tuple[Dict, Dict]:

        return self._request_client.prepare_batch_request(

            params,

            headers,

            cookie=self.cookie,

            cookie_dict=self._cookie_dict,

            ms_token=self._get_ms_token(),

            sign_js=self._sign_js,

            on_sign_error=lambda e: logger.warning(f"签名失败: {e}"),

        )

    async def _request(self, url: str, params: Dict, headers: Dict) -> Dict:

        self.last_error = ""

        try:
            client = await self._get_client()
            response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()
            status_code = _api_status_code(data)
            if status_code is not None and status_code != 0:
                # HTTP 200 但业务失败（Cookie 失效 / 风控 / 参数错误）：统一转成
                # 既有的 {"error": ...} 契约，服务层的错误分支才能识别，
                # 不再被当成 aweme_list 为空的"正常空页"
                status_msg = str(data.get("status_msg") or "")
                self.last_error = (
                    f"接口返回错误 [{status_code}]: {status_msg or '无描述'}"
                    "（Cookie 可能已失效或触发风控，请重新获取 Cookie 后再试）"
                )
                logger.error(f"{self.last_error} {url}")
                return {"error": self.last_error, "status_code": status_code, "status_msg": status_msg}
            return data

        except httpx.HTTPStatusError as e:

            self.last_error = f"HTTP错误 [{e.response.status_code}]: {url}"

            logger.error(self.last_error)

            return {"error": self.last_error}

        except httpx.TimeoutException:

            self.last_error = f"请求超时: {url}"

            logger.error(self.last_error)

            return {"error": self.last_error}

        except httpx.RequestError as e:

            self.last_error = f"网络错误: {e}"

            logger.error(self.last_error)

            return {"error": self.last_error}

        except (json.JSONDecodeError, httpx.DecodingError) as e:

            self.last_error = f"请求失败: {e}"

            logger.error(self.last_error)

            return {"error": self.last_error}

    async def fetch_videos(self, sec_user_id: str, max_cursor: int = 0, count: int = 30) -> Dict:

        url = "https://www.douyin.com/aweme/v1/web/aweme/post/"

        params = {

            "sec_user_id": sec_user_id,

            "max_cursor": str(max_cursor),

            "count": str(count),

            "from_user_page": "1",

            "publish_video_strategy_type": "2",

            "show_live_replay_strategy": "1",

            "need_time_list": "1"

        }

        params, headers = await self._prepare_params(params, {})

        return await self._request(url, params, headers)

    async def fetch_comments(self, aweme_id: str, cursor: int = 0, count: int = 50) -> Dict:

        url = "https://www.douyin.com/aweme/v1/web/comment/list/"

        params = {

            "aweme_id": aweme_id,

            "cursor": str(cursor),

            "count": str(count),

            "item_type": "0"

        }

        params, headers = await self._prepare_params(params, {})

        return await self._request(url, params, headers)

    async def fetch_replies(self, aweme_id: str, comment_id: str, cursor: int = 0, count: int = 50) -> Dict:

        url = "https://www.douyin.com/aweme/v1/web/comment/list/reply/"

        params = {

            "item_id": aweme_id,

            "comment_id": comment_id,

            "cursor": str(cursor),

            "count": str(count),

            "item_type": "0"

        }

        params, headers = await self._prepare_params(params, {})

        if self._sign_js:

            try:

                query = build_query(params)

                a_bogus = self._sign_js.call('sign_reply', query, headers["User-Agent"])

                params["a_bogus"] = a_bogus

            except (AttributeError, TypeError) as e:

                logger.warning(f"签名失败: {e}")

        return await self._request(url, params, headers)

    async def fetch_work_detail(self, aweme_id: str) -> Dict:

        """获取作品详情 (替代 douyin_api.DouyinAPI.get_work_info)"""

        url = f"{self.HOST}/aweme/v1/web/aweme/detail/"

        params = {"aweme_id": aweme_id}

        params, headers = await self._prepare_params(params, {})

        return await self._request(url, params, headers)

    async def fetch_user_profile(self, sec_user_id: str) -> Dict:

        """获取用户信息 (替代 douyin_api.DouyinAPI.get_user_info)"""

        url = f"{self.HOST}/aweme/v1/web/user/profile/other/"

        params = {

            "sec_user_id": sec_user_id,

            "publish_video_strategy_type": "2",

            "source": "channel_pc_web",

            "personal_center_strategy": "1",

        }

        params, headers = await self._prepare_params(params, {})

        return await self._request(url, params, headers)

    async def fetch_live_info(self, live_id: str) -> Optional[Dict]:

        """获取直播间信息 (替代 douyin_api.DouyinAPI.get_live_info)"""

        from bs4 import BeautifulSoup

        url = f"https://live.douyin.com/{live_id}"

        live_headers = {

            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",

            "accept-language": "zh-CN,zh;q=0.9",

            "cache-control": "no-cache",

            "pragma": "no-cache",

            "referer": "https://live.douyin.com/?from_nav=1",

            "sec-fetch-dest": "empty",

            "sec-fetch-mode": "navigate",

            "sec-fetch-site": "same-origin",

            "upgrade-insecure-requests": "1",

            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",

        }

        try:

            client = await self._get_client()

            response = await client.get(url, headers=live_headers)

            response.raise_for_status()

            ttwid = response.cookies.get("ttwid", "")

            soup = BeautifulSoup(response.text, 'html.parser')

            scripts = soup.select('script[nonce]')

            for script in scripts:

                if script.string is not None and 'roomId' in script.string:

                    try:

                        user_id = re.findall(r'\\"user_unique_id\\":\\"(\d+)\\"', script.string)[0]

                        room_id = re.findall(r'\\"roomId\\":\\"(\d+)\\"', script.string)[0]

                        user_unique_id = re.findall(r'\\"user_unique_id\\":\\"(\d+)\\"', script.string)[0]

                        room_info = re.findall(

                            r'\\"roomInfo\\":\{\\"room\\":\{\\"id_str\\":\\".*?\\",\\"status\\":(.*?),'

                            r'\\"status_str\\":\\".*?\\",\\"title\\":\\"(.*?)\\"', script.string)[0]

                        anchor_id = re.findall(r'\\"anchor\\":\{\\"id_str\\":\\"(\d+)\\"', script.string)[0]

                        sec_uid = re.findall(r'\\"sec_uid\\":\\"(.*?)\\"', script.string)[0]
                        anchor_identity = _live_anchor_identity(script.string)

                        # 提取拉流地址（失败只记 debug，不改变现有行为）
                        stream_urls = {}
                        try:
                            stream_urls = extract_stream_urls(script.string)
                        except Exception:
                            logger.debug("[直播] 提取拉流地址失败，跳过")

                        return {

                            "room_id": room_id,

                            "user_id": user_id,

                            "user_unique_id": user_unique_id,

                            "anchor_id": anchor_id,

                            "sec_uid": sec_uid,

                            "anchor_nickname": anchor_identity["anchor_nickname"],

                            "anchor_user_id": anchor_identity["anchor_user_id"] or anchor_id,

                            "anchor_display_id": anchor_identity["anchor_display_id"],

                            "anchor_sec_uid": anchor_identity["anchor_sec_uid"] or sec_uid,

                            "ttwid": ttwid,

                            "room_status": room_info[0],

                            "room_title": room_info[1],

                            "stream_urls": stream_urls if room_id else {},
                        }

                    except (IndexError, re.error, KeyError):

                        pass

            return None

        except httpx.HTTPStatusError as e:

            self.last_error = f"HTTP错误 [{e.response.status_code}]: {url}"

            logger.error(self.last_error)

            return None

        except httpx.RequestError as e:

            self.last_error = f"网络错误: {e}"

            logger.error(self.last_error)

            return None

    async def fetch_webcast_detail(self, user_id: str, room_id: str, url: str) -> bytes:

        """获取直播间详情 (替代 douyin_api.DouyinAPI.get_webcast_detail)"""

        api = "/webcast/im/fetch/"

        params = {

            "resp_content_type": "protobuf",

            "did_rule": "3",

            "device_id": "",

            "app_name": "douyin_web",

            "endpoint": "live_pc",

            "support_wrds": "1",

            "user_unique_id": str(user_id),

            "identity": "audience",

            "need_persist_msg_count": "15",

            "insert_task_id": "",

            "live_reason": "",

            "room_id": room_id,

            "version_code": "180800",

            "last_rtt": "0",

            "live_id": "1",

            "aid": "6383",

            "fetch_rule": "1",

            "cursor": "",

            "internal_ext": "",

            "device_platform": "web",

            "cookie_enabled": "true",

            "screen_width": "2560",

            "screen_height": "1440",

            "browser_language": "en",

            "browser_platform": "Win32",

            "browser_name": "Mozilla",

            "browser_version": "5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",

            "browser_online": "true",

            "tz_name": "Asia/Shanghai",

        }

        params, headers = await self._prepare_params(params, {})

        headers["origin"] = "https://live.douyin.com"

        headers["referer"] = url

        try:

            client = await self._get_client()

            response = await client.get(f"https://live.douyin.com{api}", params=params, headers=headers)

            response.raise_for_status()

            return response.content

        except httpx.HTTPStatusError as e:

            self.last_error = f"HTTP错误 [{e.response.status_code}]: {url}"

            logger.error(self.last_error)

            return b""

        except httpx.RequestError as e:

            self.last_error = f"网络错误: {e}"

            logger.error(self.last_error)

            return b""

    async def fetch_user_all_works(self, sec_user_id: str, max_pages: int = 200, *, should_cancel=None) -> list:

        """获取用户全部作品 (替代 douyin_api.DouyinAPI.get_user_all_work_info)"""

        all_items = []

        cursor = 0

        page = 0

        while page < max_pages:
            if should_cancel and should_cancel():
                break

            data = await self.fetch_videos(sec_user_id, cursor)
            if not isinstance(data, dict) or data.get("error"):
                # 错误响应不再当作"空页/已到末尾"：抛出让调用方区分"没作品"与"Cookie 失效/风控"
                raise CollectApiError.from_response(
                    data,
                    endpoint="aweme/post",
                    context=f"获取用户 {sec_user_id[:20]}... 作品列表第 {page + 1} 页失败（已获取 {len(all_items)} 条）",
                )
            items = data.get("aweme_list", [])

            all_items.extend(items)

            if data.get("has_more") != 1:

                break

            last_cursor = cursor

            cursor = data.get("max_cursor", 0)

            if cursor == last_cursor:

                logger.warning(f"作品分页游标未前进，提前终止: {sec_user_id[:20]}... cursor={cursor}")

                break

            page += 1

        return all_items

    async def search_general_work(self, query: str, sort_type: str = "0", publish_time: str = "0",

                                   offset: str = "0", filter_duration: str = "", search_range: str = "",

                                   content_type: str = "") -> Dict:

        """搜索综合频道作品 (替代 douyin_api.DouyinAPI.search_general_work)"""

        url = f"{self.HOST}/aweme/v1/web/general/search/single/"


        params = {

            "search_channel": "aweme_general",

            "enable_history": "1",

            "filter_selected": r'{"sort_type":"%s","publish_time":"%s","filter_duration":"%s",'

                               r'"search_range":"%s","content_type":"%s"}' % (sort_type, publish_time,

                                                                              filter_duration, search_range,

                                                                              content_type),

            "keyword": query,

            "search_source": "tab_search",

            "query_correct_type": "1",

            "is_filter_search": "1",

            "from_group_id": "",

            "offset": offset,

            "count": "25",

            "need_filter_settings": "1" if offset == "0" else "0",

            "list_type": "single",

        }

        params, headers = await self._prepare_params(params, {})

        return await self._request(url, params, headers)

    async def search_some_general_work(self, query: str, num: int, sort_type: str = "0",

                                        publish_time: str = "0", filter_duration: str = "",

                                        search_range: str = "", content_type: str = "", *, should_cancel=None) -> list:

        """搜索指定数量综合频道作品 (替代 douyin_api.DouyinAPI.search_some_general_work)

        内置分页保护：最大页数、空页终止、重复 offset 检测。"""

        MAX_PAGES = 50

        offset = "0"

        work_list = []

        pages = 0

        seen_offsets: set[str] = set()

        while pages < MAX_PAGES:
            if should_cancel and should_cancel():
                break

            pages += 1

            res_json = await self.search_general_work(query, sort_type, publish_time, offset,
                                                       filter_duration, search_range, content_type)
            if not isinstance(res_json, dict) or res_json.get("error"):
                raise CollectApiError.from_response(
                    res_json,
                    endpoint="general/search",
                    context=f"搜索「{query}」第 {pages} 页失败（已获取 {len(work_list)} 条）",
                )
            works = res_json.get("data", [])

            if not works:

                break

            work_list.extend(works)

            if res_json.get("has_more") != 1 or len(work_list) >= num:

                break

            offset = str(int(offset) + len(works))

            if offset in seen_offsets:

                break

            seen_offsets.add(offset)

        if len(work_list) > num:

            work_list = work_list[:num]

        return work_list

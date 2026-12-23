
import os


import inspect

import threading

from abc import ABC, abstractmethod

from typing import Any, List, Dict, Optional


import execjs

from services.collect.api import DouyinAPI

from services.collect.downloader import MediaDownloader

from services.collect.logger import logger

from services.collect.services.storage import StorageManager

from services.collect.helpers import safe_str

from services.collect.field_config import CollectConfig
from services.collect.errors import TaskCancelledError

_COMPILED_JS_LOCK = threading.Lock()

_COMPILED_SIGN_JS: Dict[tuple, Any] = {}


def _get_compiled_sign_js() -> Any:
    """Compile services/collect/douyin.js once and reuse it across API instances.

    The compiled context is cached per (path, mtime); when the file changes
    the cache is invalidated on the next call.
    """
    js_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'douyin.js')

    try:

        mtime = os.path.getmtime(js_path) if os.path.exists(js_path) else None

    except OSError:

        mtime = None

    if mtime is None:

        logger.warning(f"签名JS文件不存在: {js_path}")

        return None

    key = (js_path, mtime)

    with _COMPILED_JS_LOCK:

        if _COMPILED_SIGN_JS and key not in _COMPILED_SIGN_JS:

            _COMPILED_SIGN_JS.clear()

            try:

                from services.collect.js_signer import close_shared_signers

                close_shared_signers(js_path)

            except Exception:

                pass

        compiled = _COMPILED_SIGN_JS.get(key)

        if compiled is None:

            try:

                from services.collect.js_signer import get_shared_signer

                compiled = get_shared_signer(js_path, mtime)

                logger.debug("签名JS加载成功（常驻 Node）")

            except Exception as e:

                logger.warning(f"常驻签名进程不可用，回退 execjs: {e}")

                try:

                    with open(js_path, 'r', encoding='utf-8') as f:

                        compiled = execjs.compile(f.read())

                    logger.debug("签名JS加载成功（execjs 回退）")

                except (OSError, execjs.Error) as e:

                    logger.warning(f"签名JS加载失败: {e}")

                    return None

            _COMPILED_SIGN_JS[key] = compiled

    return compiled


def _load_sign_js_cached(self) -> None:
    """DouyinAPI._load_sign_js 的缓存版替换（经 _install_sign_js_cache 安装）。"""
    self._sign_js = _get_compiled_sign_js()


def _install_sign_js_cache() -> None:
    """将 DouyinAPI._load_sign_js 替换为缓存版；以函数名做防重复替换守卫。"""
    if DouyinAPI._load_sign_js.__name__ != _load_sign_js_cached.__name__:
        DouyinAPI._load_sign_js = _load_sign_js_cached


_install_sign_js_cache()

class BaseService(ABC):

    data_type: str = ""

    id_field: str = ""

    table_name: str = ""

    csv_filename: str = ""

    media_fields: Dict[str, str] = {}

    has_avatar_sticker: bool = False

    def __init__(self, sec_uid: str, cookie: str = ""):

        self.sec_uid = sec_uid

        self.api = DouyinAPI(cookie)

        self.user_manager = CollectConfig()

        self.storage = StorageManager(

            sec_uid=sec_uid,

            data_type=self.data_type,

            table_name=self.table_name,

            id_field=self.id_field,

            csv_filename=self.csv_filename

        )

        self.downloader: Optional[MediaDownloader] = None

        self.data_dir = self.storage.data_dir

        os.makedirs(self.data_dir, exist_ok=True)

    def init_downloader(self):

        if self.downloader is None:

            config = self.user_manager.get_crawler_config()

            media_root = self.user_manager.get_runtime_media_root()

            self.downloader = MediaDownloader(

                upload_dir=media_root,

                sec_uid=self.sec_uid,

                max_workers=config.get('download_threads', 5)

            )

    @staticmethod
    def raise_if_cancelled(should_cancel) -> None:

        if should_cancel and should_cancel():

            raise TaskCancelledError("任务已被用户停止")

    async def close(self):

        """关闭 API 客户端与下载器（兼容协程/同步 close 方法）。"""

        for closer in (self.api, self.downloader):

            if closer is None:

                continue

            try:

                result = closer.close()

                if inspect.isawaitable(result):

                    await result

            except Exception:

                pass

    def _extract_user_info(self, raw_item: Dict) -> Dict:

        user = raw_item.get('user', {})

        return {

            'user_nickname': safe_str(user.get('nickname')),

            'user_unique_id': safe_str(user.get('unique_id')),

            'user_avatar': safe_str(((user.get('avatar_thumb', {}) or {}).get('url_list') or [None])[0]),

        }

    def _extract_image_urls(self, raw_item: Dict) -> Optional[str]:

        image_list = raw_item.get('image_list', [])

        if image_list and len(image_list) > 0:

            origin_url = image_list[0].get('origin_url', {})

            url_list = origin_url.get('url_list', [])

            if url_list:

                return str(url_list)

        return None

    def _extract_sticker_url(self, raw_item: Dict) -> Optional[str]:

        sticker = raw_item.get('sticker', {})

        static_url = sticker.get('static_url', {})

        url_list = static_url.get('url_list', [None])

        return safe_str(url_list[0] if url_list else None)

    def _merge_updates(self, base: Dict, new: Dict) -> None:

        for item_id, updates in new.items():

            if item_id not in base:

                base[item_id] = {}

            base[item_id].update(updates)

    def _merge_stats(self, total: Dict, new: Dict) -> None:

        for key, value in new.items():

            if isinstance(value, (int, float)):

                total[key] = total.get(key, 0) + value

    @abstractmethod

    async def fetch(self, **kwargs) -> Any:

        pass

    @abstractmethod

    def process(self, raw_items: List[Dict], **kwargs) -> List[Dict]:

        pass

    @abstractmethod

    async def run(self, **kwargs) -> Dict:

        pass

    async def download_media(self, items: List[Dict], aweme_id: str = None,

                             update_urls: bool = True, video_timestamp: int = None,

                             video_quality: str = "auto",

                             skip_downloaded_media: bool = False, should_cancel=None) -> Dict:

        self.init_downloader()

        media_config = self.user_manager.get_media_download_for_type(self.data_type)

        if skip_downloaded_media:

            media_config = dict(media_config)

            media_config['_skip_downloaded_media'] = True

        def batch_update_callback(updates: Dict):

            if updates and update_urls:

                update_result = self.storage.update_urls(updates, aweme_id, video_timestamp=video_timestamp)

                if update_result < 0:

                    logger.error("媒体链接更新失败（CSV更新异常）")

        result = await self.downloader.download_items_media(

            items, self.id_field, self.media_fields, media_config,

            update_callback=batch_update_callback,

            video_timestamp=video_timestamp,

            video_quality=video_quality,

            should_cancel=should_cancel,

        )

        if self.has_avatar_sticker:

            avatar_result = await self.downloader.download_avatars_stickers(

                items, self.id_field, media_config,

                update_callback=batch_update_callback,

                video_timestamp=video_timestamp,

                should_cancel=should_cancel,

            )

            self._merge_updates(result['updates'], avatar_result['updates'])

            self._merge_stats(result['stats'], avatar_result['stats'])

        if result['updates'] and update_urls:

            update_result = self.storage.update_urls(result['updates'], aweme_id, video_timestamp=video_timestamp)

            if update_result < 0:

                logger.error("媒体链接更新失败（CSV更新异常）")

        result['stats']['updated'] = len(result['updates'])

        return result['stats']

    def _empty_stats(self) -> Dict:

        stats = {'updated': 0}

        for field in self.media_fields.keys():

            stats[field] = 0

        if self.has_avatar_sticker:

            stats['avatars'] = 0

            stats['stickers'] = 0

        return stats

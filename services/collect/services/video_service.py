
import asyncio

from datetime import datetime

from typing import List, Dict

from tqdm import tqdm

from services.collect.api import CollectApiError
from services.collect.services.base_service import BaseService
from services.collect.downloader import timestamp_to_year_month

from services.collect.logger import logger

from services.collect.helpers import safe_str, safe_int

from utils.video_quality import extract_video_variants

from services.collect.errors import TaskCancelledError

class VideoService(BaseService):

    data_type = "video"

    id_field = "aweme_id"

    table_name = "videos"

    csv_filename = "videos.csv"

    media_fields = {"images": "images", "video": "videos", "thumb": "thumbs"}

    has_avatar_sticker = False

    def __init__(self, sec_uid: str, cookie: str = "", category_id: int = 2):

        super().__init__(sec_uid, cookie)

        self.category_id = category_id

        self.init_downloader()

    async def fetch(self, page_size: int = 30, delay: float = 1.0,

                    limit: int = 0, **kwargs) -> List[Dict]:

        all_videos = []

        max_cursor = 0

        has_more = True

        retries = 0
        exhausted_error = ""
        last_status_code = None
        last_status_msg = ""

        # 重试上限从爬虫配置读取（field_config 的 max_retries，默认 3 次）
        max_retries = int(self.user_manager.get_crawler_config().get('max_retries', 3) or 3)

        pbar = tqdm(desc="采集作品", unit="条")

        while has_more and retries < max_retries:

            self.raise_if_cancelled(kwargs.get("should_cancel"))

            if limit > 0 and len(all_videos) >= limit:

                break

            try:

                response = await self.api.fetch_videos(self.sec_uid, max_cursor, page_size)

                # API 层出错时返回 {"error": ...} 字典，显式识别并按错误页退避重试，
                # 避免错误响应被当成"正常结束"导致作品列表静默截断
                if not isinstance(response, dict):

                    error_info = f"响应格式异常: {type(response).__name__}"

                elif response.get("error"):

                    error_info = response.get("error")

                else:

                    error_info = None

                if error_info:
                    logger.error(f"[{self.sec_uid[:20]}...] 作品接口返回错误: {error_info}")
                    if isinstance(response, dict):
                        last_status_code = response.get("status_code")
                        last_status_msg = str(response.get("status_msg") or "")
                    retries += 1

                    if retries >= max_retries:

                        exhausted_error = f"[{self.sec_uid[:20]}...] 作品接口连续失败 {retries} 次，最后错误: {error_info}"

                        break

                    await asyncio.sleep(delay * retries)

                    continue

                aweme_list = response.get("aweme_list", [])

                has_more = response.get("has_more", False)

                logger.debug(f"API响应: aweme_list={len(aweme_list)}, has_more={has_more}, max_cursor={response.get('max_cursor')}")

                if aweme_list:

                    if limit > 0:

                        remaining = limit - len(all_videos)

                        aweme_list = aweme_list[:remaining]

                    all_videos.extend(aweme_list)

                    pbar.update(len(aweme_list))

                    last_cursor = max_cursor

                    max_cursor = response.get("max_cursor", 0)

                    has_more = response.get("has_more", False)

                    retries = 0

                    if has_more and max_cursor == last_cursor:

                        logger.warning(f"作品分页游标未前进，提前终止: {self.sec_uid[:20]}... cursor={max_cursor}")

                        break

                elif has_more:

                    # 空列表但声明还有下一页：游标未前进或异常页，按错误页处理而非静默退出
                    logger.error(f"[{self.sec_uid[:20]}...] 作品接口返回空列表但 has_more=True，按错误页重试")

                    retries += 1

                    if retries >= max_retries:

                        exhausted_error = f"[{self.sec_uid[:20]}...] 作品接口连续返回异常页 {retries} 次（空列表但 has_more=True）"

                        break

                    await asyncio.sleep(delay * retries)

                    continue

                else:

                    # 空列表且没有下一页：正常采集结束
                    break

                if has_more:

                    await asyncio.sleep(delay)

            except (asyncio.CancelledError, TaskCancelledError):

                # 取消必须立即传播：不重试、不当作普通失败处理。Python 3.12 中
                # asyncio.CancelledError 继承自 BaseException，本不会被下面的
                # except Exception 捕获；但 TaskCancelledError（RuntimeError
                # 子类）会被宽泛捕获后当作失败重试。这里显式捕获两类取消异常
                # 并原样抛出，确保取消后立即退出，同时关闭进度条避免泄漏
                pbar.close()

                raise

            except Exception as e:

                logger.error(f"[{self.sec_uid[:20]}...] 获取视频失败: {e}")

                retries += 1

                if retries >= max_retries:

                    exhausted_error = f"[{self.sec_uid[:20]}...] 获取作品列表连续失败 {retries} 次: {e}"

                    break

                await asyncio.sleep(delay * retries)

        pbar.close()

        if exhausted_error:
            # 重试耗尽：抛出带 status_code 的 CollectApiError（RuntimeError 子类），
            # 编排器据此给出"接口返回错误 / Cookie 失效"的可读提示
            raise CollectApiError(exhausted_error, status_code=last_status_code, status_msg=last_status_msg)

        return all_videos

    def process(self, raw_videos: List[Dict], **kwargs) -> List[Dict]:

        processed = []

        source_target = kwargs.get("source_target", "")

        output_tag = kwargs.get("output_tag", "")

        for video in raw_videos:

            aweme_id = video.get("aweme_id", "")

            if not aweme_id:

                continue

            images = []

            raw_images = video.get("images") or []

            for img in raw_images:

                url_list = img.get("url_list", [])

                if url_list:

                    images.append(url_list)

            video_urls = []

            video_obj = video.get("video") or {}

            video_variants = extract_video_variants(video_obj)

            play_addr = video_obj.get("play_addr") or {}

            if play_addr.get("url_list"):

                video_urls = play_addr["url_list"]

            thumb_urls = []

            origin_cover = video_obj.get("origin_cover") or {}

            if origin_cover.get("url_list"):

                thumb_urls = origin_cover["url_list"]

            processed.append({

                "aweme_id": aweme_id,

                "desc": safe_str(video.get("desc")),

                "create_time": safe_int(video.get("create_time")),

                "images": str(images) if images else None,

                "video": str(video_variants or video_urls) if (video_variants or video_urls) else None,

                "thumb": str(thumb_urls) if thumb_urls else None,

                "sec_uid": self.sec_uid,

                "category_id": self.category_id,

                "source_target": safe_str(source_target),

                "output_tag": safe_str(output_tag),

            })

        return processed

    def _new_media_items(self, processed: List[Dict]) -> List[Dict]:

        if not processed:

            return []

        storage_config = self.user_manager.get_storage_for_type(self.data_type)

        existing_ids: set = set()

        sample_item = processed[0]

        if storage_config.get("csv", True):

            existing_ids.update(

                self.storage._normalize_existing_ids(  # noqa: SLF001

                    self.storage._get_existing_ids_from_csv(),  # noqa: SLF001

                    sample_item,

                )

            )

        if storage_config.get("database", True):

            existing_ids.update(

                self.storage._normalize_existing_ids(  # noqa: SLF001

                    self.storage._get_existing_ids_from_db(),  # noqa: SLF001

                    sample_item,

                )

            )

        if not storage_config.get("csv", True) and not storage_config.get("database", True):

            return []

        seen = set()

        new_items = []

        for item in processed:

            item_id = item.get(self.id_field)

            if not item_id or item_id in seen:

                continue

            seen.add(item_id)

            if item_id not in existing_ids:

                new_items.append(item)

        return new_items

    def _existing_media_rows_by_id(self) -> Dict[str, Dict]:

        storage_config = self.user_manager.get_storage_for_type(self.data_type)

        rows_by_id: Dict[str, Dict] = {}

        sources = []

        if storage_config.get("csv", True):

            sources.append("csv")

        if storage_config.get("database", True):

            sources.append("db")

        for source in sources:

            try:

                rows = self.storage.load(source)

            except Exception as exc:

                logger.warning(f"读取已有作品媒体记录失败 ({source}): {exc}")

                continue

            for row in rows:

                item_id = str(row.get(self.id_field) or "")

                if item_id and item_id not in rows_by_id:

                    rows_by_id[item_id] = row

        return rows_by_id

    def _media_items_with_downloaded_files(self, processed: List[Dict]) -> List[Dict]:

        if not processed:

            return []

        self.init_downloader()

        existing_rows = self._existing_media_rows_by_id()

        items: List[Dict] = []

        seen = set()

        for item in processed:

            item_id = str(item.get(self.id_field) or "")

            if not item_id or item_id in seen:

                continue

            seen.add(item_id)

            merged = dict(item)

            existing = existing_rows.get(item_id, {})

            item_year_month = timestamp_to_year_month(existing.get("create_time") or item.get("create_time"))

            for field, folder in self.media_fields.items():

                saved_value = existing.get(field)

                if not saved_value:

                    continue

                if self.downloader._saved_media_complete(  # noqa: SLF001

                    saved_value,

                    folder,

                    item_year_month,

                ):

                    merged[field] = saved_value

            items.append(merged)

        return items

    async def run(self, page_size: int = 30, delay: float = 1.0, limit: int = 0, **kwargs) -> Dict:

        logger.info(f"开始采集用户 {self.sec_uid[:20]}... 的作品")

        start_time = datetime.now()

        raw_videos = await self.fetch(page_size, delay, limit, should_cancel=kwargs.get("should_cancel"))

        processed = self.process(

            raw_videos,

            source_target=kwargs.get("source_target", ""),

            output_tag=kwargs.get("output_tag", ""),

        )

        skip_downloaded_media = bool(kwargs.get("skip_downloaded_media", False))

        media_items = self._media_items_with_downloaded_files(processed) if skip_downloaded_media else self._new_media_items(processed)

        save_result = self.storage.save(processed)

        media_result = {}

        if self.user_manager.get_media_download_for_type(self.data_type):

            self.raise_if_cancelled(kwargs.get("should_cancel"))

            if media_items:

                media_result = await self.download_media(

                    media_items,

                    update_urls=True,

                    video_quality=kwargs.get("video_quality", "auto"),

                    skip_downloaded_media=skip_downloaded_media,

                    should_cancel=kwargs.get("should_cancel"),

                )

            else:

                media_result = self._empty_stats()

        end_time = datetime.now()

        duration = (end_time - start_time).total_seconds()

        result = {

            'total': len(raw_videos),

            'new': max(save_result['csv'], save_result['db']),

            'new_csv': save_result['csv'],

            'new_db': save_result['db'],

            'media': media_result,

            'duration': f"{duration:.1f}秒"

        }

        logger.log_user_action(self.sec_uid, '作品采集完成', result)

        return result

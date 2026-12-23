
import asyncio

from datetime import datetime

from typing import List, Dict

from tqdm import tqdm

from services.collect.services.base_service import BaseService

from services.collect.logger import logger

from services.collect.helpers import safe_str, safe_int

class CommentService(BaseService):

    data_type = "comment"

    id_field = "cid"

    table_name = "comments"

    csv_filename = "comments.csv"

    media_fields = {"image_list": "images"}

    has_avatar_sticker = True

    async def fetch(self, aweme_id: str, page_size: int = 50,

                    delay: float = 0.8, **kwargs) -> Dict:

        all_comments = []

        cursor = 0

        has_more = 1

        failed = 0

        error = ""

        while has_more:

            self.raise_if_cancelled(kwargs.get("should_cancel"))

            try:

                response = await self.api.fetch_comments(aweme_id, cursor, page_size)

                if isinstance(response, dict) and response.get("error"):

                    failed += 1

                    error = response.get("error")

                    break

                comments = response.get("comments", [])

                if isinstance(comments, list):

                    all_comments.extend(comments)

                has_more = response.get("has_more", 0)

                last_cursor = cursor

                cursor = response.get("cursor", 0)

                if has_more and cursor == last_cursor:

                    logger.warning(f"评论分页游标未前进，提前终止: {aweme_id} cursor={cursor}")

                    break

                if has_more:

                    await asyncio.sleep(delay)

            except Exception as e:

                failed += 1

                error = str(e)

                logger.error(f"获取评论失败 {aweme_id}: {e}")

                break

        return {"items": all_comments, "failed": failed, "error": error}

    def process(self, raw_comments: List[Dict], aweme_id: str = None, **kwargs) -> List[Dict]:

        processed = []

        source_target = kwargs.get("source_target", "")

        output_tag = kwargs.get("output_tag", "")

        for c in raw_comments:

            cid = c.get('cid')

            if not cid:

                continue

            user_info = self._extract_user_info(c)

            processed.append({

                "aweme_id": aweme_id,

                "cid": str(cid),

                "text": safe_str(c.get('text')),

                "image_list": self._extract_image_urls(c),

                "digg_count": safe_int(c.get('digg_count')),

                "create_time": safe_int(c.get('create_time')),

                "user_nickname": user_info['user_nickname'],

                "user_unique_id": user_info['user_unique_id'],

                "user_avatar": user_info['user_avatar'],

                "sticker": self._extract_sticker_url(c),

                "reply_comment_total": safe_int(c.get('reply_comment_total')),

                "ip_label": safe_str(c.get('ip_label')),

                "source_target": safe_str(source_target),

                "output_tag": safe_str(output_tag),

            })

        return processed

    async def run(self, source: str = 'db', aweme_ids: List[str] = None,

                  page_size: int = 50, delay: float = 0.8, limit: int = 0,

                  **kwargs) -> Dict:

        if aweme_ids is None:

            aweme_ids = self.storage.get_video_ids(source, limit)

        if not aweme_ids:

            logger.warning(f"用户 {self.sec_uid[:20]}... 没有需要采集的视频")

            return {'total': 0, 'new': 0, 'videos': 0}

        logger.info(f"开始采集用户 {self.sec_uid[:20]}... 的评论，共 {len(aweme_ids)} 个视频")

        start_time = datetime.now()

        stats = {'total': 0, 'new': 0, 'new_csv': 0, 'new_db': 0, 'videos': len(aweme_ids), 'failed': 0}

        video_timestamps = self.storage.get_video_timestamps(source)

        video_timestamps.update(kwargs.get("video_timestamps_override", {}))

        for index, aweme_id in enumerate(tqdm(aweme_ids, desc="采集评论", unit="视频")):

            self.raise_if_cancelled(kwargs.get("should_cancel"))

            fetch_result = await self.fetch(aweme_id, page_size, delay, should_cancel=kwargs.get("should_cancel"))

            stats['failed'] += fetch_result.get('failed', 0)

            if fetch_result.get('failed'):

                logger.error(f"评论采集失败 {aweme_id}: {fetch_result.get('error') or '未知错误'}")

            raw_comments = fetch_result.get('items', [])

            processed = self.process(

                raw_comments,

                aweme_id=aweme_id,

                source_target=kwargs.get("source_target", ""),

                output_tag=kwargs.get("output_tag", ""),

            )

            if processed:

                stats['total'] += len(processed)

                video_ts = video_timestamps.get(aweme_id)

                save_result = self.storage.save(processed, aweme_id, video_timestamp=video_ts)

                # 双写去重：CSV 与 DB 各自保存后，取并集作为本次新增数
                stats['new'] += len(save_result['csv_ids'] | save_result['db_ids'])

                stats['new_csv'] += save_result['csv']

                stats['new_db'] += save_result['db']

            if index + 1 < len(aweme_ids):

                await asyncio.sleep(delay)

        stats['duration'] = f"{(datetime.now() - start_time).total_seconds():.1f}秒"

        logger.log_user_action(self.sec_uid, '评论采集完成', stats)

        return stats


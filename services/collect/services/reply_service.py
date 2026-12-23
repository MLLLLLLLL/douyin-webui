
import asyncio

from datetime import datetime

from typing import List, Dict

from tqdm import tqdm

from services.collect.services.base_service import BaseService

from services.collect.services.storage import StorageManager

from services.collect.logger import logger

from services.collect.helpers import safe_str, safe_int

from services.collect.errors import TaskCancelledError

class ReplyService(BaseService):

    data_type = "reply"

    id_field = "cid"

    table_name = "replies"

    csv_filename = "replies.csv"

    media_fields = {"image_list": "images"}

    has_avatar_sticker = True

    async def fetch(self, aweme_id: str, comment_id: str, page_size: int = 50,

                    delay: float = 0.2, **kwargs) -> Dict:

        all_replies = []

        cursor = 0

        has_more = 1

        failed = 0

        error = ""

        while has_more:

            self.raise_if_cancelled(kwargs.get("should_cancel"))

            try:

                response = await self.api.fetch_replies(aweme_id, comment_id, cursor, page_size)

                if isinstance(response, dict) and response.get("error"):

                    failed += 1

                    error = response.get("error")

                    break

                replies = response.get("comments", [])

                if isinstance(replies, list):

                    all_replies.extend(replies)

                has_more = response.get("has_more", 0)

                last_cursor = cursor

                cursor = response.get("cursor", 0)

                if has_more and cursor == last_cursor:

                    logger.warning(f"回复分页游标未前进，提前终止: {comment_id} cursor={cursor}")

                    break

                if has_more:

                    await asyncio.sleep(delay)

            except Exception as e:

                failed += 1

                error = str(e)

                logger.error(f"获取回复失败 {comment_id}: {e}")

                break

        return {"items": all_replies, "failed": failed, "error": error}

    def process(self, raw_replies: List[Dict], aweme_id: str = None,

                comment_id: str = None, **kwargs) -> List[Dict]:

        processed = []

        source_target = kwargs.get("source_target", "")

        output_tag = kwargs.get("output_tag", "")

        for r in raw_replies:

            cid = r.get('cid')

            if not cid:

                continue

            user_info = self._extract_user_info(r)

            processed.append({

                "aweme_id": aweme_id,

                "cid": str(cid),

                "comment_id": safe_str(comment_id),

                "reply_id": safe_str(r.get('reply_id')),

                "reply_to_reply_id": safe_str(r.get('reply_to_reply_id', '0')),

                "text": safe_str(r.get('text')),

                "image_list": self._extract_image_urls(r),

                "digg_count": safe_int(r.get('digg_count')),

                "create_time": safe_int(r.get('create_time')),

                "user_nickname": user_info['user_nickname'],

                "user_unique_id": user_info['user_unique_id'],

                "user_avatar": user_info['user_avatar'],

                "sticker": self._extract_sticker_url(r),

                "reply_to_username": safe_str(r.get('reply_to_username')),

                "ip_label": safe_str(r.get('ip_label')),

                "source_target": safe_str(source_target),

                "output_tag": safe_str(output_tag),

            })

        return processed

    async def _fetch_comment_reply(self, aweme_id: str, comment: Dict, 

                                   page_size: int, delay: float,

                                   semaphore: asyncio.Semaphore,

                                   source_target: str = "",

                                   output_tag: str = "", should_cancel=None) -> List[Dict]:

        async with semaphore:

            comment_id = comment.get('cid')

            if not comment_id:

                return []

            self.raise_if_cancelled(should_cancel)

            fetch_result = await self.fetch(aweme_id, comment_id, page_size, delay, should_cancel=should_cancel)

            if fetch_result.get("failed"):

                logger.error(f"回复采集失败 {comment_id}: {fetch_result.get('error') or '未知错误'}")

            raw_replies = fetch_result.get("items", [])

            processed = self.process(

                raw_replies,

                aweme_id=aweme_id,

                comment_id=comment_id,

                source_target=source_target,

                output_tag=output_tag,

            )

        await asyncio.sleep(delay)

        return {"items": processed, "failed": fetch_result.get("failed", 0)}

    async def run(self, source: str = 'db', page_size: int = 50, delay: float = 0.2,

                  limit: int = 0, skip_existing: bool = False, concurrency: int = 3,

                  aweme_ids: List[str] = None, **kwargs) -> Dict:

        # 评论 ID 必须读 comments 数据（comments_*.csv / comments 表）；
        # reply 存储按自身 stem 只会匹配到 replies_*.csv，永远为空。
        comment_storage = StorageManager(

            sec_uid=self.sec_uid,

            data_type="comment",

            table_name="comments",

            id_field="cid",

            csv_filename="comments.csv",

        )

        # 指定作品时把 aweme_ids 下推到存储层，按 comments 表 / 评论 CSV 直接过滤；
        # 不再先按 videos JOIN 取全量再事后过滤（作品链接目标没有 videos 记录，
        # 旧实现在这里永远得到空列表并提示"没有需要采集回复的评论"）
        scoped_aweme_ids = [str(item) for item in aweme_ids] if aweme_ids else None
        comments = comment_storage.get_comment_ids(source, video_limit=limit, aweme_ids=scoped_aweme_ids)

        if not comments:

            logger.warning(f"用户 {self.sec_uid[:20]}... 没有需要采集回复的评论")

            return {'total': 0, 'new': 0, 'comments': 0}

        from collections import defaultdict

        video_comments = defaultdict(list)

        for c in comments:

            video_comments[c['aweme_id']].append(c)

        logger.info(f"开始采集用户 {self.sec_uid[:20]}... 的回复，共 {len(comments)} 条评论，{len(video_comments)} 个视频 (并发数: {concurrency})")

        start_time = datetime.now()

        stats = {'total': 0, 'new': 0, 'new_csv': 0, 'new_db': 0, 'comments': len(comments), 'videos': len(video_comments), 'failed': 0}

        semaphore = asyncio.Semaphore(concurrency)

        video_timestamps = self.storage.get_video_timestamps(source)

        video_timestamps.update(kwargs.get("video_timestamps_override", {}))

        for aweme_id, video_comment_list in tqdm(video_comments.items(), desc="采集回复", unit="视频"):

            self.raise_if_cancelled(kwargs.get("should_cancel"))

            # 每批最多 50 条 gather，避免单个视频评论过多时一次性创建上万协程
            for start in range(0, len(video_comment_list), 50):

                chunk = video_comment_list[start:start + 50]

                tasks = [

                    asyncio.ensure_future(

                        self._fetch_comment_reply(

                            aweme_id,

                            comment,

                            page_size,

                            delay,

                            semaphore,

                            kwargs.get("source_target", ""),

                            kwargs.get("output_tag", ""),

                            kwargs.get("should_cancel"),

                        )

                    )

                    for comment in chunk

                ]

                try:

                    results = await asyncio.gather(*tasks, return_exceptions=True)

                except asyncio.CancelledError:

                    # 外层任务被取消：gather 已取消全部子任务但未等待回收，
                    # 这里显式等待回收后再传播，避免子任务在 client 关闭后残留运行
                    for task in tasks:

                        if not task.done():

                            task.cancel()

                    await asyncio.gather(*tasks, return_exceptions=True)

                    raise

                # 取消处理：任一子任务被取消时，显式取消同批其余 pending 任务并等待
                # 回收后重新抛出，避免兄弟任务继续占用 semaphore 与 httpx 连接
                # （service.close() 关闭 client 后残留任务会报错刷日志）
                cancelled_results = [
                    r for r in results
                    if isinstance(r, (asyncio.CancelledError, TaskCancelledError))
                ]

                if cancelled_results:

                    for task in tasks:

                        if not task.done():

                            task.cancel()

                    await asyncio.gather(*tasks, return_exceptions=True)

                    raise cancelled_results[0]

                # 普通异常：按失败记录日志与计数（保持既有错误计数语义）
                for result in results:

                    if isinstance(result, Exception):

                        logger.error(f"回复采集任务异常: {result}")

                        stats['failed'] += 1

                # 仅从正常返回的 dict 结果收集数据与失败计数：
                # 异常对象没有 .get()，直接汇总会抛 AttributeError，导致同一视频
                # 后续批次的成功结果也无法保存（P1 回归）
                dict_results = [r for r in results if isinstance(r, dict)]

                stats['failed'] += sum(result.get('failed', 0) for result in dict_results)

                all_replies = [reply for result in dict_results for reply in result.get('items', [])]

                if all_replies:

                    stats['total'] += len(all_replies)

                    video_ts = video_timestamps.get(aweme_id)

                    save_result = self.storage.save(all_replies, aweme_id, video_timestamp=video_ts)

                    # 双写去重：CSV 与 DB 各自保存后，取并集作为本次新增数（与评论侧口径一致）
                    stats['new'] += len(save_result['csv_ids'] | save_result['db_ids'])

                    stats['new_csv'] += save_result['csv']

                    stats['new_db'] += save_result['db']

        stats['duration'] = f"{(datetime.now() - start_time).total_seconds():.1f}秒"

        logger.log_user_action(self.sec_uid, '回复采集完成', stats)

        return stats


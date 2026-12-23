
from __future__ import annotations

from datetime import datetime

from typing import Dict, List

from services.collect.services.base_service import BaseService

from services.collect.logger import logger

from services.collect.helpers import safe_int, safe_str

from services.collect.bridge import CurrentBridge

class ProfileService(BaseService):

    data_type = "profile"

    id_field = "sec_uid"

    table_name = "profiles"

    csv_filename = "profiles.csv"

    media_fields = {"avatar": "avatars"}

    has_avatar_sticker = False

    async def fetch(self, source_target: str | None = None, **kwargs) -> List[Dict]:

        profile = await CurrentBridge.fetch_user_profile(self.sec_uid, self.api.cookie, source_target=source_target)

        return [profile] if profile else []

    def process(self, raw_items: List[Dict], **kwargs) -> List[Dict]:

        processed = []

        for item in raw_items:

            sec_uid = safe_str(item.get("sec_uid"))

            if not sec_uid:

                continue

            processed.append(

                {

                    "sec_uid": sec_uid,

                    "nickname": safe_str(item.get("nickname")),

                    "user_unique_id": safe_str(item.get("user_unique_id")),

                    "signature": safe_str(item.get("signature")),

                    "following_count": safe_int(item.get("following_count")),

                    "follower_count": safe_int(item.get("follower_count")),

                    "total_favorited": safe_int(item.get("total_favorited")),

                    "aweme_count": safe_int(item.get("aweme_count")),

                    "user_age": safe_int(item.get("user_age")),

                    "gender": safe_str(item.get("gender")),

                    "avatar": safe_str(item.get("avatar")),

                    "ip_location": safe_str(item.get("ip_location")),

                    "source_target": safe_str(item.get("source_target")),

                    "updated_at": safe_str(item.get("updated_at")),

                }

            )

        return processed

    async def run(self, source_target: str | None = None, **kwargs) -> Dict:

        logger.info(f"开始采集用户 {self.sec_uid[:20]}... 的资料")

        start_time = datetime.now()

        raw_items = await self.fetch(source_target=source_target)

        processed = self.process(raw_items)

        save_result = self.storage.save(processed)

        duration = (datetime.now() - start_time).total_seconds()

        result = {

            "total": len(processed),

            # 双写去重：CSV 与 DB 各自保存后，取并集作为本次新增数
            "new": len(save_result["csv_ids"] | save_result["db_ids"]),

            "new_csv": save_result["csv"],

            "new_db": save_result["db"],

            "duration": f"{duration:.1f}秒",

        }

        logger.log_user_action(self.sec_uid, "资料采集完成", result)

        return result

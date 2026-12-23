
from __future__ import annotations

import re

from datetime import datetime

from typing import Any

from services.collect.services.profile_service import ProfileService

from services.collect.services.video_service import VideoService

from utils.douyin_fields import gender_text


def _sec_uid_from_user_url(user_url: str) -> str:

    match = re.search(r"/user/([^/?]+)", user_url or "")

    return match.group(1) if match else ""


def _set_runtime_csv_root(output_dir: str | None):
    if not output_dir:
        return None, None
    from services.collect.field_config import CollectConfig

    config = CollectConfig()
    previous = config.get_runtime_csv_root()
    config.set_runtime_csv_root(str(output_dir))
    return config, previous


def _restore_runtime_csv_root(config, previous) -> None:
    if config is None:
        return
    if previous:
        config.set_runtime_csv_root(previous)
    else:
        config.clear_runtime_csv_root()


def export_profile_from_current_user(user: dict[str, Any], source_target: str = "", output_tag: str = "current_engine",
                                     output_dir: str | None = None) -> dict[str, int]:

    sec_uid = user.get("sec_uid", "")

    if not sec_uid:

        return {"csv": 0, "db": 0}

    config, previous = _set_runtime_csv_root(output_dir)

    try:
        service = ProfileService(sec_uid, "")
        payload = [{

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

            "avatar": ((user.get("avatar_thumb") or {}).get("url_list") or [""])[0],

            "ip_location": user.get("ip_location", ""),

            "source_target": source_target,

            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),

        }]

        return service.storage.save(payload)

    finally:

        _restore_runtime_csv_root(config, previous)


def export_current_work_infos(work_infos: list[dict[str, Any]], output_tag: str = "current_engine",
                              output_dir: str | None = None) -> dict[str, int]:

    if not work_infos:

        return {"csv": 0, "db": 0}

    total = {"csv": 0, "db": 0}

    grouped: dict[str, list[dict[str, Any]]] = {}

    for work in work_infos:

        sec_uid = _sec_uid_from_user_url(work.get("user_url", ""))

        if not sec_uid:

            continue

        grouped.setdefault(sec_uid, []).append(

            {

                "aweme_id": work.get("work_id", ""),

                "desc": work.get("desc", ""),

                "create_time": work.get("create_time", 0),

                "images": str(work.get("images", [])) if work.get("images") else None,

                "video": str(work.get("video_variants") or [work.get("video_addr")]) if work.get("video_addr") else None,

                "thumb": str([work.get("video_cover")]) if work.get("video_cover") else None,

                "sec_uid": sec_uid,

                "category_id": 2,

                "source_target": work.get("work_url", ""),

                "output_tag": output_tag,

            }

        )

    config, previous = _set_runtime_csv_root(output_dir)

    try:
        for sec_uid, payload in grouped.items():

            service = VideoService(sec_uid, "")

            result = service.storage.save(payload)

            total["csv"] += result.get("csv", 0)

            total["db"] += result.get("db", 0)
    finally:
        _restore_runtime_csv_root(config, previous)

    return total

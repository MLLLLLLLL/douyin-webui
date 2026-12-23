
"""深度采集的轻量配置：字段映射、存储/媒体开关、运行时目录状态。

原批量采集字段配置拆分而来，仅保留采集相关的
配置部分（字段定义、默认开关、运行时目录状态）；批量采集的 UserManager
（账号/任务管理部分已随批量采集模块一并移除）。
"""

from __future__ import annotations


from contextvars import ContextVar

from copy import deepcopy

from typing import Any


DEFAULT_FIELDS = {

    "profile": [

        "sec_uid",

        "nickname",

        "user_unique_id",

        "signature",

        "following_count",

        "follower_count",

        "total_favorited",

        "aweme_count",

        "user_age",

        "gender",

        "avatar",

        "ip_location",

        "source_target",

        "updated_at",

    ],

    "video": [

        "aweme_id",

        "desc",

        "create_time",

        "images",

        "video",

        "thumb",

        "sec_uid",

        "category_id",

        "source_target",

        "output_tag",

    ],

    "comment": [

        "aweme_id",

        "cid",

        "text",

        "image_list",

        "digg_count",

        "create_time",

        "user_nickname",

        "user_unique_id",

        "user_avatar",

        "sticker",

        "reply_comment_total",

        "ip_label",

        "source_target",

        "output_tag",

    ],

    "reply": [

        "aweme_id",

        "cid",

        "comment_id",

        "reply_id",

        "reply_to_reply_id",

        "text",

        "image_list",

        "digg_count",

        "create_time",

        "user_nickname",

        "user_unique_id",

        "user_avatar",

        "sticker",

        "reply_to_username",

        "ip_label",

        "source_target",

        "output_tag",

    ],

}

FIELD_LABELS = {

    "profile": {

        "sec_uid": "sec_uid",

        "nickname": "昵称",

        "user_unique_id": "用户唯一ID",

        "signature": "签名",

        "following_count": "关注数量",

        "follower_count": "粉丝数量",

        "total_favorited": "获赞总数",

        "aweme_count": "作品数量",

        "user_age": "年龄",

        "gender": "性别",

        "avatar": "头像",

        "ip_location": "IP归属地",

        "source_target": "来源目标",

        "updated_at": "更新时间",

    },

    "video": {

        "aweme_id": "作品ID",

        "desc": "作品描述",

        "create_time": "发布时间戳",

        "images": "图片列表",

        "video": "视频地址",

        "thumb": "封面地址",

        "sec_uid": "sec_uid",

        "category_id": "分类ID",

        "source_target": "来源目标",

        "output_tag": "输出标签",

    },

    "comment": {

        "aweme_id": "作品ID",

        "cid": "评论ID",

        "text": "评论内容",

        "image_list": "图片列表",

        "digg_count": "点赞数量",

        "create_time": "发布时间戳",

        "user_nickname": "用户昵称",

        "user_unique_id": "用户唯一ID",

        "user_avatar": "用户头像",

        "sticker": "表情包",

        "reply_comment_total": "回复数量",

        "ip_label": "IP归属地",

        "source_target": "来源目标",

        "output_tag": "输出标签",

    },

    "reply": {

        "aweme_id": "作品ID",

        "cid": "评论ID",

        "comment_id": "所属评论ID",

        "reply_id": "回复ID",

        "reply_to_reply_id": "回复目标ID",

        "text": "回复内容",

        "image_list": "图片列表",

        "digg_count": "点赞数量",

        "create_time": "发布时间戳",

        "user_nickname": "用户昵称",

        "user_unique_id": "用户唯一ID",

        "user_avatar": "用户头像",

        "sticker": "表情包",

        "reply_to_username": "回复目标用户名",

        "ip_label": "IP归属地",

        "source_target": "来源目标",

        "output_tag": "输出标签",

    },

}

# 默认存储开关：DB + CSV 双写
DEFAULT_STORAGE_CONFIG = {

    "profile": {"database": True, "csv": True},

    "video": {"database": True, "csv": True},

    "comment": {"database": True, "csv": True},

    "reply": {"database": True, "csv": True},

}

# 默认媒体下载开关
DEFAULT_MEDIA_DOWNLOAD_CONFIG = {

    "profile": {"avatars": True},

    "video": {"images": True, "videos": True, "thumbs": True},

    "comment": {"images": True, "avatars": True, "stickers": True},

    "reply": {"images": True, "avatars": True, "stickers": True},

}

# 默认爬虫配置
DEFAULT_CRAWLER_CONFIG = {

    "page_size": 30,

    "max_retries": 3,

    "request_delay": 1.0,

    "download_threads": 3,

    "timeout": 60,

}

# 运行时状态按 asyncio task 隔离（ContextVar），避免并发任务互相覆盖
_runtime_csv_root: ContextVar[str | None] = ContextVar("collect_runtime_csv_root", default=None)

_runtime_media_root: ContextVar[str | None] = ContextVar("collect_runtime_media_root", default=None)

_runtime_user_display_names: ContextVar[dict[str, str] | None] = ContextVar(
    "collect_runtime_user_display_names", default=None
)

_runtime_download_media: ContextVar[bool] = ContextVar("collect_runtime_download_media", default=False)

_runtime_storage_mode: ContextVar[str] = ContextVar("collect_runtime_storage_mode", default="both")


def _sanitize_path_part(value: str) -> str:
    from utils.filename_safety import safe_component

    return safe_component(value, fallback="", max_length=64)


class CollectConfig:
    """深度采集轻量配置单例（接口对齐原 UserManager 的非任务管理部分）。"""

    _instance = None

    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    # ——— 运行时目录状态 ———

    def set_runtime_csv_root(self, csv_root: str | None) -> None:
        _runtime_csv_root.set(str(csv_root).strip() if csv_root else None)

    def clear_runtime_csv_root(self) -> None:
        _runtime_csv_root.set(None)

    def get_runtime_csv_root(self) -> str | None:
        return _runtime_csv_root.get()

    def set_runtime_media_root(self, media_root: str | None) -> None:
        _runtime_media_root.set(str(media_root).strip() if media_root else None)

    def get_runtime_media_root(self) -> str | None:
        return _runtime_media_root.get()

    def set_runtime_user_display_name(self, sec_uid: str | None, display_name: str | None) -> None:
        sec_uid = str(sec_uid or "").strip()
        display_name = str(display_name or "").strip()
        if sec_uid and display_name:
            names = dict(_runtime_user_display_names.get() or {})
            names[sec_uid] = display_name
            _runtime_user_display_names.set(names)

    def get_runtime_csv_dir_name(self, sec_uid: str) -> str:
        raw_sec_uid = str(sec_uid or "").strip()
        safe_sec_uid = _sanitize_path_part(raw_sec_uid) or "unknown_user"
        display_name = _sanitize_path_part((_runtime_user_display_names.get() or {}).get(raw_sec_uid, ""))
        return f"{display_name}_{safe_sec_uid}" if display_name else safe_sec_uid

    # ——— 任务级开关（由编排器按任务设置，ContextVar 隔离并发） ———

    def set_download_media(self, enabled: bool) -> None:
        _runtime_download_media.set(bool(enabled))

    def set_storage_mode(self, mode: str) -> None:
        _runtime_storage_mode.set(mode if mode in ("both", "csv", "database", "none") else "both")

    # ——— 配置读取（与任务管理无关的静态部分） ———

    def get_storage_for_type(self, data_type: str) -> dict[str, bool]:
        storage = deepcopy(DEFAULT_STORAGE_CONFIG.get(data_type, {"database": True, "csv": True}))
        mode = _runtime_storage_mode.get()
        if mode == "csv":
            return {"database": False, "csv": True}
        if mode == "database":
            return {"database": True, "csv": False}
        if mode == "none":
            return {"database": False, "csv": False}
        return storage

    def get_media_download_for_type(self, data_type: str) -> dict[str, bool]:
        if not _runtime_download_media.get():
            return {}
        return deepcopy(DEFAULT_MEDIA_DOWNLOAD_CONFIG.get(data_type, {}))

    def get_crawler_config(self) -> dict[str, Any]:
        return deepcopy(DEFAULT_CRAWLER_CONFIG)

    # ——— 字段映射 ———

    def get_fields(self, data_type: str) -> list[str]:
        return DEFAULT_FIELDS.get(data_type, [])

    def get_field_labels(self, data_type: str) -> dict[str, str]:
        return FIELD_LABELS.get(data_type, {})

    def get_reverse_field_labels(self, data_type: str) -> dict[str, str]:
        labels = self.get_field_labels(data_type)
        return {v: k for k, v in labels.items()}

    def filter_data(self, data: dict[str, Any], data_type: str) -> dict[str, Any]:
        export_fields = self.get_fields(data_type)
        return {k: v for k, v in data.items() if k in export_fields}

    def filter_batch(self, data_list: list[dict[str, Any]], data_type: str) -> list[dict[str, Any]]:
        return [self.filter_data(d, data_type) for d in data_list]

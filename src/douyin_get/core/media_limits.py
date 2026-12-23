
from __future__ import annotations

import os

DEFAULT_MAX_IMAGE_BYTES = 50 * 1024 * 1024

DEFAULT_MAX_VIDEO_BYTES = 2 * 1024 * 1024 * 1024

DEFAULT_MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024

def _env_int(name: str, default: int) -> int:

    value = os.getenv(name)

    if value is None or value.strip() == "":

        return default

    try:

        parsed = int(value)

    except ValueError:

        return default

    return parsed if parsed > 0 else default

def max_image_bytes() -> int:

    return _env_int("DOUYIN_GET_MAX_IMAGE_BYTES", DEFAULT_MAX_IMAGE_BYTES)

def max_video_bytes() -> int:

    return _env_int("DOUYIN_GET_MAX_VIDEO_BYTES", DEFAULT_MAX_VIDEO_BYTES)

def max_upload_bytes() -> int:

    return _env_int("DOUYIN_GET_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES)

def max_bytes_for_kind(kind: str) -> int:

    return max_video_bytes() if kind == "video" else max_image_bytes()

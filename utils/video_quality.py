
from __future__ import annotations

from typing import Any


QUALITY_HEIGHTS = {

    "540p": 540,

    "720p": 720,

    "1080p": 1080,

}

def _to_int(value: Any) -> int:

    try:

        return int(value or 0)

    except (TypeError, ValueError):

        return 0

def first_url(value: Any) -> str:

    if isinstance(value, dict):

        urls = value.get("url_list") or []

        if isinstance(urls, list):

            for url in urls:

                if isinstance(url, str) and url.strip():

                    return url

        url = value.get("url")

        return url if isinstance(url, str) and url.strip() else ""

    if isinstance(value, str):

        return value if value.strip() else ""

    return ""

def normalize_video_variant(variant: dict[str, Any]) -> dict[str, Any] | None:

    url = first_url(variant.get("url"))

    play_addr = variant.get("play_addr") or {}

    if not url:

        url = first_url(play_addr)

    if not url:

        return None

    width = _to_int(variant.get("width") or play_addr.get("width"))

    height = _to_int(variant.get("height") or play_addr.get("height"))

    bit_rate = _to_int(variant.get("bit_rate") or variant.get("bitrate"))

    quality = (

        variant.get("quality_type")

        or variant.get("quality")

        or variant.get("gear_name")

        or variant.get("format")

        or ""

    )

    return {

        "url": url,

        "width": width,

        "height": height,

        "bit_rate": bit_rate,

        "quality": str(quality),

    }

def extract_video_variants(video: dict[str, Any]) -> list[dict[str, Any]]:

    variants: list[dict[str, Any]] = []

    seen: set[str] = set()

    for item in video.get("bit_rate") or []:

        if not isinstance(item, dict):

            continue

        variant = normalize_video_variant(item)

        if variant and variant["url"] not in seen:

            variants.append(variant)

            seen.add(variant["url"])

    play_addr = video.get("play_addr") or {}

    fallback_url = first_url(play_addr)

    if fallback_url and fallback_url not in seen:

        variants.append(

            {

                "url": fallback_url,

                "width": _to_int(play_addr.get("width")),

                "height": _to_int(play_addr.get("height")),

                "bit_rate": 0,

                "quality": "default",

            }

        )

    return variants

def choose_video_variant(

    variants: list[dict[str, Any]] | tuple[dict[str, Any], ...],

    preference: str = "auto",

) -> dict[str, Any] | None:

    normalized: list[dict[str, Any]] = []

    for item in variants or []:

        if isinstance(item, dict):

            variant = normalize_video_variant(item)

            if variant:

                normalized.append(variant)

        elif isinstance(item, str) and item.startswith(("http://", "https://")):

            normalized.append(

                {

                    "url": item,

                    "width": 0,

                    "height": 0,

                    "bit_rate": 0,

                    "quality": "url",

                }

            )

    if not normalized:

        return None

    ranked = sorted(

        normalized,

        key=lambda item: (_to_int(item.get("height")), _to_int(item.get("bit_rate"))),

    )

    if preference == "lowest":

        return ranked[0]

    if preference in {"auto", "highest", ""}:

        return ranked[-1]

    target = QUALITY_HEIGHTS.get(preference)

    if target is None:

        return ranked[-1]

    return min(

        ranked,

        key=lambda item: (

            abs((_to_int(item.get("height")) or target) - target),

            -_to_int(item.get("bit_rate")),

        ),

    )

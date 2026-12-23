"""统一的路径组件与文件名净化。

所有写入磁盘的用户可控文本（标题、昵称、关键词、任务名）都应经过这里，
避免各模块各用一套规则导致同名覆盖、Windows 保留名、尾随点/空格等问题。
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

_INVALID_PATH_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_SPACE_RUN = re.compile(r'\s+')
_UNDERSCORE_RUN = re.compile(r"_+")
_FULLWIDTH_PUNCT = str.maketrans({
    "：": ":", "／": "/", "＼": "\\", "？": "?", "＊": "*",
    "＜": "<", "＞": ">", "｜": "|", "＂": '"',
})
_RESERVED_NAMES = re.compile(
    r"(?i)^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])$"
)


def _clean(value: str) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).translate(_FULLWIDTH_PUNCT)
    text = _INVALID_PATH_CHARS.sub("_", text)
    text = _SPACE_RUN.sub(" ", text).strip()
    text = _UNDERSCORE_RUN.sub("_", text)
    return text.strip(" ._")


def _guard_reserved(text: str) -> str:
    stem = text.rsplit(".", 1)[0] if "." in text else text
    return "_" + text if _RESERVED_NAMES.fullmatch(stem) else text


def _fit(text: str, fallback: str, max_length: int) -> str:
    """把已净化的文本裁到长度上限，并保证结果再次净化后不变。"""
    if max_length > 0 and len(text) > max_length:
        text = text[:max_length].strip(" ._")
        if not text:
            text = _guard_reserved(_clean(fallback)) or "未命名"
            text = text[:max_length].strip(" ._") or "x"
    return text


def safe_component(value: object, fallback: str = "未命名", max_length: int = 80) -> str:
    """净化单个路径组件；保留中文、日文与 emoji，只移除文件系统不接受的字符。"""
    text = _guard_reserved(_clean(value))
    if not text:
        text = _guard_reserved(_clean(fallback)) or "未命名"
    return _fit(text, fallback, max_length)


def _safe_filename_once(text: str, fallback: str, max_length: int) -> str:
    suffix = Path(text).suffix
    if len(suffix) > 16 or suffix in {".", ".."}:
        suffix = ""
    if max_length > 0:
        if len(suffix) >= max_length:
            suffix = ""
        stem_limit = max(1, max_length - len(suffix))
    else:
        stem_limit = 0
    stem = safe_component(text[:-len(suffix)] if suffix else text, fallback=fallback, max_length=stem_limit)
    return f"{stem}{suffix}"


def safe_filename(value: object, fallback: str = "文件", max_length: int = 180) -> str:
    """净化完整文件名并保留扩展名，适合下载响应或 ZIP 成员名。"""
    text = _clean(value)
    if not text:
        return safe_component(fallback, fallback="文件", max_length=max_length)
    # 截断后可能让原本超长而被丢弃的扩展名重新变短；迭代到不动点，
    # 保证 safe_filename(safe_filename(x)) == safe_filename(x)。
    result = _safe_filename_once(text, fallback, max_length)
    for _ in range(3):
        candidate = _safe_filename_once(result, fallback, max_length)
        if candidate == result:
            break
        result = candidate
    return result

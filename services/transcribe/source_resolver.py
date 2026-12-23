# coding: utf-8
"""音频转写 —— 视频来源与路径解析。


- 手动本地路径：做扩展名、普通文件、允许根目录与最终解析路径校验；
- ``downloaded`` 来源类型仅保留任务创建 API 兼容（历史任务），
  Web 界面已不再提供下载记录入口。
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

from services.collect.database import get_database
from services.collect.downloader import timestamp_to_year_month
from services.collect.security import validate_sec_uid
from utils.app_paths import get_runtime_root

from .media_tools import probe_media
from .models import InvalidMediaError, SourceNotFoundError

# 手动本地路径允许的扩展名（V2 §7.2）：视频 + 常见音频格式。
# 「识别音频」动作可直接选音频文件；「分离音频」动作对视频/音频都适用。
_ALLOWED_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".flv", ".m4v", ".ts",
    ".mp3", ".wav", ".aac", ".flac", ".ogg", ".opus", ".m4a", ".wma", ".amr",
}


def _is_url(value) -> bool:
    return bool(value) and (str(value).startswith("http://") or str(value).startswith("https://"))


def _flatten_names(value) -> list[str]:
    """递归展平 ``videos.video`` 字段为本地文件名列表（URL 与空值剔除）。"""
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or _is_url(cleaned):
            return []
        try:
            parsed = ast.literal_eval(cleaned)
        except (ValueError, SyntaxError, RecursionError, MemoryError):
            return [cleaned]
        if parsed == cleaned:  # 解析结果仍是原字符串（非法字面量），视为纯文件名
            return [cleaned]
        return _flatten_names(parsed)
    if isinstance(value, (list, tuple)):
        names: list[str] = []
        for item in value:
            names.extend(_flatten_names(item))
        return names
    return []


def _is_safe_name(name: str) -> bool:
    """安全相对文件名判断：非 URL、非绝对路径、不含 ``..`` 穿越。"""
    if not name or _is_url(name):
        return False
    p = Path(name)
    return not p.is_absolute() and ".." not in p.parts


def _video_root(sec_uid: str) -> Path:
    """下载目录：``datas/media_datas/collect/<sec_uid>/videos``。"""
    runtime_root = get_runtime_root()
    safe_sec = validate_sec_uid(sec_uid)
    return runtime_root / "datas" / "media_datas" / "collect" / safe_sec / "videos"


def _resolve_video_file(sec_uid: str, video_value, create_time) -> tuple[str | None, list[str]]:
    """从 ``videos.video`` 解析并定位第一个存在且非空的本地文件。

    返回 ``(resolved_path, 候选名列表)``；未找到时 ``resolved_path`` 为 ``None``。
    """
    names = _flatten_names(video_value)
    if not names:
        return None, names
    try:
        videos_root = _video_root(sec_uid)
    except ValueError:
        return None, names
    year_month = timestamp_to_year_month(create_time)
    candidate_dirs = [videos_root / year_month, videos_root]
    for name in names:
        if not _is_safe_name(name):
            continue
        for directory in candidate_dirs:
            candidate = directory / name
            try:
                # 最终路径必须位于对应下载目录下（防路径穿越，V2 §7.1）
                resolved = candidate.resolve()
                resolved.relative_to(videos_root.resolve())
            except (ValueError, OSError):
                continue
            try:
                if resolved.is_file() and resolved.stat().st_size > 0:
                    return str(resolved), names
            except OSError:
                continue
    return None, names

def _resolve_downloaded(source: dict) -> dict:
    ref = source.get("ref") or ""
    if ":" not in ref:
        raise SourceNotFoundError(f"无效的下载引用: {ref}")
    sec_uid, aweme_id_str = ref.split(":", 1)
    try:
        aweme_id = int(aweme_id_str)
    except (ValueError, TypeError) as e:
        raise SourceNotFoundError(f"无效的 aweme_id: {aweme_id_str}") from e

    db = get_database()
    ph = db._get_placeholder()
    row = db.query_one(
        f"SELECT * FROM videos WHERE sec_uid = {ph} AND aweme_id = {ph}",
        (sec_uid, aweme_id),
    )
    if not row:
        raise SourceNotFoundError(f"下载记录不存在: {ref}")

    resolved_path, _ = _resolve_video_file(row.get("sec_uid"), row.get("video"), row.get("create_time"))
    if not resolved_path:
        raise SourceNotFoundError(f"下载的视频文件不存在: {ref}")

    probe = probe_media(resolved_path)  # 无音轨/损坏抛 InvalidMediaError
    display_name = row.get("desc") or os.path.basename(resolved_path)
    return {
        "resolved_path": resolved_path,
        "display_name": display_name,
        "media_duration_sec": probe.get("duration"),
        "media_size_bytes": probe.get("size", 0),
    }


def _allowed_roots() -> list[Path]:
    """读取 ``TRANSCRIBE_ALLOWED_ROOTS``（``os.pathsep`` 分隔）为已解析的根目录列表。

    未设置或全为空白时返回空列表，此时 ``_resolve_path`` 回退到 datas/ 沙箱规则。
    """
    raw = os.environ.get("TRANSCRIBE_ALLOWED_ROOTS", "")
    roots: list[Path] = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if not item:
            continue
        roots.append(Path(item).expanduser().resolve())
    return roots


def _is_under(path: Path, root: Path) -> bool:
    """``path`` 是否位于 ``root``（含 root 自身）之下；两侧均按已解析路径比较。"""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except (ValueError, OSError):
        return False
    return True


def _resolve_path(source: dict) -> dict:
    raw = source.get("path") or ""
    if not raw:
        raise SourceNotFoundError("未提供本地路径")

    p = Path(raw).expanduser()
    try:
        resolved = p.resolve(strict=True)
    except OSError as e:
        raise SourceNotFoundError(f"本地文件不存在或无法访问: {raw}") from e

    if not resolved.is_file():
        raise InvalidMediaError(f"路径不是普通文件: {raw}")

    if resolved.suffix.lower() not in _ALLOWED_EXTENSIONS:
        raise InvalidMediaError(f"不支持的媒体格式: {resolved.suffix}")

    roots = _allowed_roots()
    if roots:
        if not any(_is_under(resolved, root) for root in roots):
            raise SourceNotFoundError("路径不在允许的目录范围内（TRANSCRIBE_ALLOWED_ROOTS）")
    else:
        # 未配置允许根目录时，沙箱开启状态下路径必须位于 datas/ 目录子树
        # （services 层兜底，V2 §7.2）；沙箱放宽（DOUYIN_GET_OUTPUT_DIR_SANDBOX=0）
        # 时允许任意本地路径，与 Web 层转写源校验保持一致
        from utils.output_dir import output_sandbox_enabled

        if output_sandbox_enabled() and not _is_under(resolved, get_runtime_root() / "datas"):
            raise SourceNotFoundError("路径不在 datas/ 目录范围内，拒绝读取")

    probe = probe_media(str(resolved))  # 无音轨/损坏抛 InvalidMediaError
    return {
        "resolved_path": str(resolved),
        "display_name": resolved.name,
        "media_duration_sec": probe.get("duration"),
        "media_size_bytes": probe.get("size", 0),
    }


def resolve_source(source: dict) -> dict:
    """解析来源并校验媒体，返回可转写文件的元信息（V2 §7）。

    入参 ``{"type":"downloaded","ref":"sec_uid:aweme_id"}`` 或
    ``{"type":"path","path":...}``；返回
    ``{"resolved_path","display_name","media_duration_sec","media_size_bytes"}``。
    解析失败抛 ``SourceNotFoundError`` / ``InvalidMediaError``。
    """
    stype = source.get("type")
    if stype == "downloaded":
        return _resolve_downloaded(source)
    if stype == "path":
        return _resolve_path(source)
    raise InvalidMediaError(f"未知来源类型: {stype}")

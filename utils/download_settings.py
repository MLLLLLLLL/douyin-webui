# coding=utf-8
"""下载存放目录设置与原生系统文件夹选择对话框。

- 设置本身持久化在 datas/ 子树内（受安全边界保护）。
- 设置与导出均遵守输出目录沙箱；桌面端显式关闭沙箱后可选择本地任意目录。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from fastapi import HTTPException

from utils import app_paths
from utils.output_dir import ensure_public_output_path, output_sandbox_enabled, resolve_output_dir


def _settings_path() -> Path:
    return app_paths.get_runtime_root() / "datas" / "download_settings.json"


def _default_download_dir() -> Path:
    return app_paths.get_runtime_root() / "datas" / "Downloads"

_write_lock = threading.Lock()
# 串行化原生对话框，避免同时弹出多个选择框。
_picker_lock = threading.Lock()
_MAX_EXPORT_FILENAME_LENGTH = 128


def _validate_export_filename(filename: str) -> str:
    """Return a single safe filename suitable for the configured download directory."""
    name = str(filename or "").strip()
    if not name or name in {".", ".."}:
        raise ValueError("导出文件名不能为空")
    if len(name) > _MAX_EXPORT_FILENAME_LENGTH:
        raise ValueError(f"导出文件名不能超过 {_MAX_EXPORT_FILENAME_LENGTH} 个字符")
    if Path(name).name != name or "/" in name or "\\" in name:
        raise ValueError("导出文件名不能包含路径")
    if any(ord(char) < 32 or char in '<>:"|?*' for char in name):
        raise ValueError("导出文件名包含不支持的字符")
    if name.rstrip(". ") != name:
        raise ValueError("导出文件名不能以句点或空格结尾")

    stem = name.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        raise ValueError("导出文件名不能使用系统保留名称")
    return name


def _load() -> dict:
    settings_path = _settings_path()
    try:
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def get_download_dir() -> str:
    """返回当前下载存放目录的绝对路径（未设置时返回默认目录）。"""
    raw = str(_load().get("download_dir") or "").strip()
    # 每次使用都复核，防止旧配置在重新启用沙箱后仍可写出边界。
    return resolve_output_dir(
        raw or str(_default_download_dir()),
        allowed_root=app_paths.get_runtime_root() / "datas",
        sandbox=output_sandbox_enabled(),
    )


def get_download_dir_for_display() -> str:
    """返回经复核的当前目录；路径失效时返回空值，不替换或保存配置。

    仅供选择器与取消响应展示使用，实际导出必须调用 get_download_dir。
    """
    try:
        return get_download_dir()
    except HTTPException as exc:
        if exc.status_code != 422:
            raise
    except OSError:
        pass
    return ""


def set_download_dir(path: str) -> str:
    """保存下载存放目录并返回其绝对路径。"""
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("下载目录不能为空")
    resolved = resolve_output_dir(
        raw, allowed_root=app_paths.get_runtime_root() / "datas", sandbox=output_sandbox_enabled()
    )
    with _write_lock:
        settings_path = _settings_path()
        data = _load()
        data["download_dir"] = resolved
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(settings_path)
    return resolved


def pick_download_dir() -> str | None:
    """弹出原生系统文件夹选择对话框，返回所选目录；用户取消返回 None。

    本函数会阻塞直到对话框关闭，需在 worker 线程中调用
    （FastAPI 的同步端点会自动放入线程池执行）。
    """
    with _picker_lock:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            initial_dir = get_download_dir_for_display()
            if not initial_dir:
                # An invalid legacy setting must not block its own repair UI.
                # Validate the fallback outside recovery; its errors must propagate.
                # Never persist it just by opening the picker.
                initial_dir = resolve_output_dir(
                    str(_default_download_dir()),
                    allowed_root=app_paths.get_runtime_root() / "datas",
                    sandbox=output_sandbox_enabled(),
                )
            chosen = filedialog.askdirectory(
                title="选择下载存放位置",
                initialdir=initial_dir,
                mustexist=True,
            )
        finally:
            root.destroy()
        return os.path.abspath(chosen) if chosen else None


def write_export_file(filename: str, content: str) -> Path:
    """把导出内容写入当前下载目录，返回生成的文件绝对路径。

    仅允许单一文件名，拒绝路径成分以防路径穿越。
    """
    safe_name = _validate_export_filename(filename)
    target_dir = Path(get_download_dir()).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    destination = (target_dir / safe_name).resolve()
    if destination.parent != target_dir:
        raise ValueError("导出文件必须保存到下载目录")
    tmp = destination.with_suffix(destination.suffix + ".tmp")
    ensure_public_output_path(destination)
    ensure_public_output_path(tmp)
    tmp.write_text(content, encoding="utf-8-sig")
    tmp.replace(destination)
    return destination


from __future__ import annotations

import os

import sys

from pathlib import Path

def find_project_root(start: str | Path | None = None) -> Path:

    current = Path(start).resolve() if start is not None else Path(__file__).resolve()

    if current.is_file():

        current = current.parent

    for candidate in (current, *current.parents):

        if (candidate / "src" / "douyin_get").is_dir():

            return candidate

    return Path(__file__).resolve().parents[3]

def get_runtime_root() -> Path:

    """Return the directory that stores runtime config and user data.

    非空的 ``DOUYIN_GET_RUNTIME_ROOT`` 一律优先（含 frozen）。
    未设置时：frozen 用可执行文件目录，开发态用项目根。
    """

    override = os.environ.get("DOUYIN_GET_RUNTIME_ROOT", "").strip()

    if override:

        return Path(override).expanduser().resolve()

    if getattr(sys, "frozen", False):

        return Path(sys.executable).resolve().parent

    return find_project_root()

def get_bundle_root() -> Path:

    """Return the source/bundled code root for assets shipped with the app."""

    if getattr(sys, "frozen", False):

        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))

    return find_project_root()

def get_static_root() -> Path:

    return get_bundle_root() / "static"

def get_data_root() -> Path:

    return get_runtime_root() / "datas"

def get_logs_root() -> Path:

    return get_runtime_root() / "logs"

# coding=utf-8
"""直播输入的解析。

把用户输入的直播间链接/房号归一为 live_id，并解析录制目录（含沙箱与 UNC 约束）。
无状态，可被路由层与运行时共同使用。
"""

from __future__ import annotations

import re
from pathlib import Path

from utils.app_paths import get_runtime_root
from utils.output_dir import output_sandbox_enabled

def normalize_live_input(live_input: str) -> str:

    if live_input is None:

        raise ValueError("直播间链接或房号不能为空")

    value = live_input.strip()

    if not value:

        raise ValueError("直播间链接或房号不能为空")

    if value.isascii() and value.isdigit():

        return value

    match = re.fullmatch(r"https?://live\.douyin\.com/(\d+)/?", value)

    if match:

        return match.group(1)

    raise ValueError(f"无法识别直播间链接或房号: {live_input}")

def resolve_record_dir(record_dir: str = "") -> str:
    """解析录制目录。

    空值回退 runtime datas/Downloads/live；非空始终拒绝 UNC 路径（防凭据泄露），
    resolve 归一化后返回绝对路径；显式设置 DOUYIN_GET_OUTPUT_DIR_SANDBOX=1/true/yes/on 时
    限制在 runtime datas/ 子树内（防路径逃逸）。录制目录默认允许任意本地目录，
    与 Web 采集输出目录的默认值不同，故显式传入 default=False。
    """

    if not record_dir or not record_dir.strip():

        return str(get_runtime_root() / "datas" / "Downloads" / "live")

    raw = record_dir.strip()

    if raw.startswith("\\\\") or raw.startswith("//"):

        raise ValueError("录制目录不支持 UNC 网络路径，请改用本地路径")

    try:

        resolved = Path(raw).resolve()

    except (OSError, ValueError, RuntimeError) as exc:

        raise ValueError(f"无效的录制目录: {exc}")

    if output_sandbox_enabled(default=False):

        allowed = (get_runtime_root() / "datas").resolve()

        try:

            resolved.relative_to(allowed)

        except ValueError:

            raise ValueError("录制目录必须在 datas/ 目录内（沙箱模式）")

    return str(resolved)

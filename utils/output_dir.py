# coding=utf-8
"""
安全的输出目录解析模块。

Web API 写入路径都经过此模块解析。默认开启 datas/ 沙箱（安全优先）：
输出目录被限制在 get_runtime_root() / "datas" 子树内，拒绝 UNC 路径与
目录逃逸；显式设置环境变量 DOUYIN_GET_OUTPUT_DIR_SANDBOX=0/false/no/off
可放宽到任意目录（如手动填写 D:\\AIGC下载）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from fastapi import HTTPException

# Web 端输出目录沙箱开关：置为 0/false/no/off 时放宽（允许任意目录），默认开启沙箱
_SANDBOX_ENV = "DOUYIN_GET_OUTPUT_DIR_SANDBOX"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def output_sandbox_enabled(*, default: bool = True) -> bool:
    """是否启用 datas/ 输出目录沙箱限制。

    本函数是 `DOUYIN_GET_OUTPUT_DIR_SANDBOX` 的唯一解析实现。

    - Web 采集/转写输出目录：默认 True（输出限制在 datas/ 子树内），
      显式设置 0/false/no/off 才放宽到任意本地目录。
    - 直播录制目录：`dy_live` 传入 `default=False`，保持「默认可选任意目录」
      的既有产品行为。

    无法识别的取值回退到 `default`，避免拼写错误静默关闭安全边界。
    """
    raw = os.getenv(_SANDBOX_ENV, "").strip().lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    return default


def ensure_public_output_path(path: str | Path) -> None:
    """Internal download metadata is never a user output, even on desktop."""
    from utils.app_paths import get_runtime_root

    runtime = get_runtime_root()
    protected = [runtime / ".device-downloads", runtime / "datas" / "transcribe",
                 runtime / "datas" / "device_downloads"]
    records = [runtime / "datas" / "monitor_states.json", runtime / "datas" / "monitor_states.json.tmp"]
    candidate = Path(path)
    # Check both the literal directory and any resolved aliases before writing.
    absolute, resolved = candidate.absolute(), candidate.resolve()
    if (any(absolute.is_relative_to(root.absolute()) or resolved.is_relative_to(root.resolve()) for root in protected)
            or any(absolute == record.absolute() or resolved == record.resolve() for record in records)):
        raise HTTPException(status_code=422, detail="输出目录不能使用程序内部下载存储位置")


def resolve_output_dir(
    output_dir: str = "",
    default_sub: str = "",
    *,
    allowed_root: Optional[Path] = None,
    sandbox: bool = True,
) -> str:
    """解析输出目录。

    规则：
    1. 空输入 → allowed_root / default_sub。
    2. 非空输入：始终拒绝 UNC 路径（防凭据泄露）。
       - sandbox=False（放宽）：其余任意目录一律放行（abspath）。
       - sandbox=True（沙箱）：限制在 allowed_root 子树内，拒绝 .. / 盘符逃逸。

    Args:
        output_dir: 用户输入路径字符串。
        default_sub: 默认子目录名（当 output_dir 为空时）。
        allowed_root: 沙箱允许的根目录，默认 get_runtime_root() / "datas"。
        sandbox: 是否启用 datas/ 沙箱限制，默认 True（保持既有安全行为）。

    Returns:
        经过校验的绝对路径字符串。

    Raises:
        HTTPException(422): 路径不安全（UNC，或沙箱模式下逃逸 datas/）。
    """
    raw = output_dir.strip() if output_dir else ""
    # Windows accepts either separator, including mixed UNC/device prefixes.
    # Classify lexically before resolve/abspath/mkdir can touch a network share;
    # keep the original local path unchanged (backslashes are valid on POSIX).
    if raw.replace("\\", "/").startswith("//"):
        raise HTTPException(
            status_code=422,
            detail="输出目录不支持 UNC 网络路径，请改用本地路径",
        )

    if allowed_root is None:
        from utils.app_paths import get_runtime_root
        allowed_root = (get_runtime_root() / "datas").resolve()

    allowed_root = allowed_root.resolve()

    if raw:
        if not sandbox:
            # 放宽模式：允许写入任意目录（与 CLI 默认行为一致）
            base_path = os.path.abspath(raw)
        else:
            candidate = Path(raw)

            # 按字面解析（绝对路径直接 resolve，相对路径从 CWD 解析）
            try:
                resolved = candidate.resolve()
            except (OSError, ValueError, RuntimeError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid output directory path: {exc}",
                )

            # 子树检查
            def _in_allowed(p: Path) -> bool:
                try:
                    p.relative_to(allowed_root)
                    return True
                except ValueError:
                    return False

            if not _in_allowed(resolved):
                # 尝试作为 allowed_root 子目录名
                alt = (allowed_root / candidate).resolve() if not candidate.is_absolute() else None
                if alt is not None and _in_allowed(alt):
                    resolved = alt
                else:
                    raise HTTPException(
                        status_code=422,
                        detail="Output directory must be under the datas/ directory. "
                               "Use a relative name like 'my_collection' or leave empty for default.",
                    )

            base_path = str(resolved)
    else:
        base_path = str(allowed_root)
        if default_sub:
            base_path = str(allowed_root / default_sub)

    ensure_public_output_path(base_path)
    # 确保目录存在
    os.makedirs(base_path, exist_ok=True)
    return os.path.abspath(base_path)

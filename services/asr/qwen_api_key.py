# coding: utf-8
"""qwen 云 ASR（qwen-audio-3.0-asr-flash-filetrans）API Key 管理。

- 存储：``datas/secrets/qwen_asr_api_key`` 独立文件（复用 cookie 模块的
  原子写 + 权限加固模式，文件权限 600）。
- 读取：每次调用**实时读文件**，环境变量 ``ASR_QWEN_API_KEY`` 优先
  （CLI 场景兼容）→ Web 端「确认」按钮保存后立即生效，无需重启服务。
- 安全：日志与 API 响应均不回显完整 key；探测只返回是否已配置。
"""

from __future__ import annotations

import os
from pathlib import Path

# 环境变量名：CLI / 启动前注入场景优先于文件存储
_ENV_KEY = "ASR_QWEN_API_KEY"
# 密钥文件名（位于 runtime datas/secrets/ 下，随 .env 一起受权限加固保护）
_KEY_FILENAME = "qwen_asr_api_key"


def _secrets_dir() -> Path:
    from utils.app_paths import get_runtime_root

    return get_runtime_root() / "datas" / "secrets"


def _key_file() -> Path:
    return _secrets_dir() / _KEY_FILENAME


def get_qwen_api_key() -> str:
    """返回当前生效的 qwen API Key（环境变量优先，其次实时读文件）。

    每次调用都重新读取，保证 Web 端保存后热更新生效。
    """
    env_value = os.environ.get(_ENV_KEY, "").strip()
    if env_value:
        return env_value
    try:
        raw = _key_file().read_text(encoding="utf-8").strip()
        return raw
    except OSError:
        return ""


def qwen_api_key_configured() -> bool:
    """是否已配置 qwen API Key（仅返回布尔，不回显内容）。"""
    return bool(get_qwen_api_key())


def set_qwen_api_key(api_key: str) -> None:
    """原子保存 qwen API Key 到 secrets 文件（写前加固目录权限）。

    Args:
        api_key: 明文 API Key，调用方负责校验非空。
    """
    from cookie.get_douyin_cookie import harden_private_storage, restrict_private_path

    value = (api_key or "").strip()
    if not value:
        raise ValueError("API Key 不能为空")

    harden_private_storage()
    key_file = _key_file()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = key_file.with_suffix(".tmp")
    # 先写临时文件并 fsync，再原子替换（仿照 store._save_locked），
    # 崩溃窗口不会留下空/半截密钥文件
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(value + "\n")
        f.flush()
        os.fsync(f.fileno())
    restrict_private_path(tmp_path)
    os.replace(tmp_path, key_file)
    restrict_private_path(key_file)

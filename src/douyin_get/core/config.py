
from __future__ import annotations

import os

from dataclasses import dataclass

from pathlib import Path

from dotenv import load_dotenv

from .paths import get_runtime_root

@dataclass(frozen=True)

class RuntimeConfig:

    runtime_root: Path

    env_path: Path

    dy_cookies: str

    dy_live_cookies: str

def get_env_path(runtime_root: Path | None = None) -> Path:

    override = os.getenv("DOUYIN_GET_ENV_PATH")

    if override:

        return Path(override).expanduser().resolve()

    root = runtime_root or get_runtime_root()

    return root / "datas" / "secrets" / ".env"

def load_runtime_config(runtime_root: Path | None = None) -> RuntimeConfig:

    root = runtime_root or get_runtime_root()

    env_path = get_env_path(root)

    legacy_env_path = root / ".env"

    load_dotenv(dotenv_path=env_path)

    if legacy_env_path.exists() and legacy_env_path != env_path:

        load_dotenv(dotenv_path=legacy_env_path, override=False)

    return RuntimeConfig(

        runtime_root=root,

        env_path=env_path,

        dy_cookies=os.getenv("DY_COOKIES") or "",

        dy_live_cookies=os.getenv("DY_LIVE_COOKIES") or "",

    )

# coding=utf-8
"""Locate ffmpeg used by media processing features."""

from __future__ import annotations

import shutil
from pathlib import Path

_BUNDLED_BIN_DIR = Path(__file__).resolve().parent.parent / "third_party" / "bin"


def find_ffmpeg() -> str | None:
    """Return system ffmpeg first, then the optional bundled executable."""
    system = shutil.which("ffmpeg")
    if system:
        return system
    # Windows bundles ship ffmpeg.exe; Linux/macOS builds are extensionless.
    for name in ("ffmpeg.exe", "ffmpeg"):
        candidate = _BUNDLED_BIN_DIR / name
        if candidate.is_file():
            return str(candidate)
    return None

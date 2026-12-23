# coding: utf-8
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_app_entry_check_prints_runtime_root(tmp_path):
    env = os.environ.copy()
    env["DOUYIN_GET_RUNTIME_ROOT"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, str(_PROJECT_ROOT / "app_entry.py"), "--mode", "check"],
        cwd=_PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"runtime_root={tmp_path.resolve()}" in result.stdout

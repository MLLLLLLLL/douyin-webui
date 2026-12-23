
from __future__ import annotations

import sys

from pathlib import Path

def ensure_src_path(root: str | Path | None = None) -> Path:

    project_root = Path(root).resolve() if root is not None else Path(__file__).resolve().parent

    src_root = project_root / "src"

    if src_root.exists() and str(src_root) not in sys.path:

        sys.path.insert(0, str(src_root))

    return src_root

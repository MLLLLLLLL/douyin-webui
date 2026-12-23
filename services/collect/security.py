"""Small, dependency-free guards for batch-engine filesystem identifiers."""

from __future__ import annotations

import re
from pathlib import Path


_SEC_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_sec_uid(value: object) -> str:
    """Return a sec_uid that is safe to use as a path component.

    sec_uid values arrive from both user supplied URLs and remote API payloads.
    They must never be allowed to introduce path separators or traversal tokens.
    """
    sec_uid = str(value or "").strip()
    if not _SEC_UID_RE.fullmatch(sec_uid):
        raise ValueError("Invalid sec_uid")
    return sec_uid


def path_under(root: Path, *parts: str) -> Path:
    """Join path parts and prove the resolved result remains below *root*."""
    base = root.resolve()
    candidate = base.joinpath(*parts).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError("Resolved path escapes its data directory") from exc
    return candidate


from __future__ import annotations

from os import path

def resolve_execjs_cwd(*candidates: object) -> str:

    for candidate in candidates:

        if not candidate:

            continue

        candidate_path = path.abspath(str(candidate))

        if path.isdir(candidate_path):

            return candidate_path

    return path.abspath(str(candidates[-1])) if candidates else path.abspath(".")

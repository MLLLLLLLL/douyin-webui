
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
from typing import Any, Callable, Iterator

PROGRESS_MARKER = "__DG_PROGRESS__"

# Progress events are printed for CLI consumers unless an in-process listener
# has taken over.  The Web UI binds a listener for the lifetime of one
# collection so it can update the matching progress card; printing every
# 64 KB chunk there would only flood stdout.
_progress_listener: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar(
    "douyin_get_progress_listener", default=None
)


@contextmanager
def bind_progress_listener(listener: Callable[[dict[str, Any]], None]) -> Iterator[None]:
    """Send progress emitted in this execution context to ``listener`` too."""
    token = _progress_listener.set(listener)
    try:
        yield
    finally:
        _progress_listener.reset(token)

def emit_progress(scope: str, **payload) -> None:

    event = {"scope": scope, **payload}

    listener = _progress_listener.get()
    if listener is not None:
        try:
            listener(event)
        except Exception:
            # Progress reporting must never interrupt a collection.
            pass
        return

    print(

        f"{PROGRESS_MARKER} "

        f"{json.dumps(event, ensure_ascii=False, separators=(',', ':'))}",

        flush=True,

    )

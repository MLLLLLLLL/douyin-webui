# coding=utf-8
"""采集域共用异常。"""

from __future__ import annotations


class TaskCancelledError(RuntimeError):
    """Raised by collection code after a user requests that a task stop."""

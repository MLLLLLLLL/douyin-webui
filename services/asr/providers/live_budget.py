"""Shared time budget for live HTTP attempts and their existing retry loop."""

import time

from services.transcribe.models import CloudProviderError


def check_budget(provider):
    deadline = getattr(provider, "_live_deadline", None)
    if deadline is not None and time.monotonic() >= deadline:
        raise CloudProviderError("云端识别请求与重试超过时间预算", code="request_timeout")


def request_timeouts(provider, fallback):
    check_budget(provider)
    deadline = getattr(provider, "_live_deadline", None)
    if deadline is None:
        return fallback
    remaining = max(0.001, deadline - time.monotonic())
    connect = min(10.0, remaining / 3)
    return connect, max(0.001, remaining - connect)


def can_retry(provider, error):
    code = getattr(error, "code", "")
    return code == "rate_limited" or (getattr(provider, "_live_deadline", None) is not None
                                      and code in {"network_error", "provider_unavailable"})


def retry_sleep(provider, remaining):
    check_budget(provider)
    deadline = getattr(provider, "_live_deadline", None)
    duration = min(0.5, max(0.001, remaining))
    return duration if deadline is None else min(duration, max(0.001, deadline - time.monotonic()))

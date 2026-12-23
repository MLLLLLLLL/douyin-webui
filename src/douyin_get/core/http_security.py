
from __future__ import annotations

import os

import requests

DEFAULT_REQUEST_TIMEOUT = (10.0, 60.0)

def requests_verify() -> bool | str:

    """Return the TLS verification setting for requests."""

    value = os.getenv("DOUYIN_GET_TLS_VERIFY")

    if value is None or value.strip() == "":

        return True

    normalized = value.strip()

    lowered = normalized.lower()

    if lowered in {"1", "true", "yes", "on"}:

        return True

    if lowered in {"0", "false", "no", "off", "insecure"}:

        return False

    return normalized

def requests_timeout() -> tuple[float, float]:

    """Return the default connect/read timeout for requests calls."""

    value = os.getenv("DOUYIN_GET_REQUEST_TIMEOUT")

    if value is None or value.strip() == "":

        return DEFAULT_REQUEST_TIMEOUT

    parts = [part.strip() for part in value.split(",", 1)]

    try:

        if len(parts) == 1:

            timeout = float(parts[0])

            return (timeout, timeout)

        return (float(parts[0]), float(parts[1]))

    except (TypeError, ValueError):

        return DEFAULT_REQUEST_TIMEOUT

def request_get(*args, **kwargs):

    kwargs.setdefault("timeout", requests_timeout())

    return requests.get(*args, **kwargs)

def request_post(*args, **kwargs):

    kwargs.setdefault("timeout", requests_timeout())

    return requests.post(*args, **kwargs)

def request_head(*args, **kwargs):

    kwargs.setdefault("timeout", requests_timeout())

    return requests.head(*args, **kwargs)


from __future__ import annotations

import importlib.util

import os

from collections.abc import Callable, Mapping

from typing import Any

from urllib.parse import urlsplit, urlunsplit

import httpx

from .request_prep import (

    BATCH_WEB_HEADERS,

    COMMON_WEB_PARAMS,

    apply_a_bogus,

    apply_cookie_web_context,

    apply_ms_token,

    merge_web_headers,

    merge_web_params,

)

class DouyinWebRequestClient:

    """Shared async HTTP client and request-preparation boundary for Douyin Web."""

    def __init__(

        self,

        *,

        timeout: httpx.Timeout | float = 60.0,

        connect_timeout: float | None = None,

        follow_redirects: bool = True,

    ) -> None:

        self._timeout = timeout

        self._connect_timeout = connect_timeout

        self._follow_redirects = follow_redirects

        self._client: httpx.AsyncClient | None = None

    @staticmethod

    def _resolve_env_proxy() -> str | None:

        proxy_vars = (

            "HTTPS_PROXY",

            "https_proxy",

            "HTTP_PROXY",

            "http_proxy",

            "ALL_PROXY",

            "all_proxy",

        )

        socks_supported = importlib.util.find_spec("socksio") is not None

        for name in proxy_vars:

            raw_proxy = (os.environ.get(name) or "").strip()

            if not raw_proxy:

                continue

            parts = urlsplit(raw_proxy)

            scheme = parts.scheme.lower()

            if scheme == "socks":

                scheme = "socks5"

                raw_proxy = urlunsplit((scheme, parts.netloc, parts.path, parts.query, parts.fragment))

            if scheme.startswith("socks") and not socks_supported:

                continue

            try:

                httpx.Proxy(raw_proxy)

            except (ImportError, ValueError):

                continue

            return raw_proxy

        return None

    async def get_client(self) -> httpx.AsyncClient:

        if self._client is None or self._client.is_closed:

            timeout = self._timeout

            if self._connect_timeout is not None and isinstance(timeout, int | float):

                timeout = httpx.Timeout(float(timeout), connect=self._connect_timeout)

            client_kwargs: dict[str, Any] = {

                "timeout": timeout,

                "follow_redirects": self._follow_redirects,

                "trust_env": False,

            }

            proxy = self._resolve_env_proxy()

            if proxy:

                client_kwargs["proxy"] = proxy

            self._client = httpx.AsyncClient(**client_kwargs)

        return self._client

    async def close(self) -> None:

        if self._client and not self._client.is_closed:

            await self._client.aclose()

            self._client = None

    async def __aenter__(self) -> "DouyinWebRequestClient":

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:

        await self.close()

        return False

    def prepare_batch_request(

        self,

        params: Mapping[str, Any],

        headers: Mapping[str, Any] | None,

        *,

        cookie: str,

        cookie_dict: Mapping[str, Any],

        ms_token: str,

        sign_js: Any = None,

        on_sign_error: Callable[[Exception], None] | None = None,

    ) -> tuple[dict[str, Any], dict[str, Any]]:

        merged_params = merge_web_params(

            params,

            common_params=COMMON_WEB_PARAMS,

            custom_overrides_common=False,

            stringify_custom_values=False,

            drop_none=False,

        )

        merged_headers = merge_web_headers(

            headers,

            common_headers=BATCH_WEB_HEADERS,

            custom_overrides_common=False,

            cookie=cookie,

        )

        apply_ms_token(merged_params, ms_token)

        apply_cookie_web_context(

            merged_params,

            cookie_dict,

            include_device_profile=True,

            include_uifid=True,

        )

        apply_a_bogus(

            merged_params,

            merged_headers,

            sign_js,

            method="sign_datail",

            on_error=on_sign_error,

        )

        return merged_params, merged_headers

# coding: utf-8
"""常驻 Node 签名进程的回归测试：协议、并发与崩溃恢复。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from services.collect.js_signer import PersistentSigner

_JS_PATH = Path(__file__).resolve().parents[1] / "services" / "collect" / "douyin.js"
_QUERY = "device_platform=webapp&aid=6383&sec_user_id=MS4wLjABAAAAtest&max_cursor=0&count=20"
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/132.0.0.0"


@pytest.fixture(scope="module")
def signer():
    instance = PersistentSigner(_JS_PATH)
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.parametrize("method", ["sign_datail", "sign_reply"])
def test_signer_returns_signature_shape(signer, method):
    result = signer.call(method, _QUERY, _UA)
    assert isinstance(result, str)
    assert 100 <= len(result) <= 300
    assert all(32 < ord(char) < 127 for char in result)


def test_signer_serializes_concurrent_callers(signer):
    results: list[str] = []
    errors: list[BaseException] = []

    def worker():
        try:
            for _ in range(20):
                results.append(signer.call("sign_datail", _QUERY, _UA))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 160
    assert all(results)


def test_signer_recovers_after_child_process_exit(signer):
    first = signer.call("sign_datail", _QUERY, _UA)
    assert first

    proc = signer._proc
    assert proc is not None
    proc.kill()
    proc.wait(timeout=5)

    second = signer.call("sign_datail", _QUERY, _UA)
    assert second


def test_douyin_api_uses_persistent_signer():
    import asyncio

    from services.collect.api import DouyinAPI
    from services.collect.services import base_service

    api = DouyinAPI("sessionid=test")
    try:
        assert base_service._get_compiled_sign_js() is not None
        assert api._sign_js is not None
        assert hasattr(api._sign_js, "call")
    finally:
        asyncio.run(api.close())

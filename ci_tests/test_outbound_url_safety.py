# coding=utf-8
"""出站 URL 的 SSRF 校验基线。

`validate_public_http_url` 是 API Profile、ASR 云端 Provider 与 LLM 精析共用的
出站安全边界。此前没有直接用例，只有沿途的 ProfileValidationError 断言间接覆盖，
改动它无法验证行为是否保持。本文件用 IP 字面量锁定判定规则，不依赖 DNS。

覆盖：
- 私网 / 环回 / 链路本地（含云元数据地址）/ 保留段一律拒绝；
- 非 http(s)、含 userinfo、缺主机名一律拒绝；
- 公网 IP 字面量放行，并去掉尾部斜杠。
"""

from __future__ import annotations

import pytest

from services.api_profiles.models import ProfileValidationError
from services.api_profiles.security import validate_public_http_url


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/v1",
    "http://127.1.2.3/v1",
    "http://10.0.0.5/v1",
    "http://172.16.3.4/v1",
    "http://192.168.1.1/v1",
    "http://169.254.169.254/latest/meta-data",
    "http://0.0.0.0/v1",
    "http://100.64.0.1/v1",
    "http://192.0.0.8/v1",
])
def test_rejects_non_public_addresses(url):
    with pytest.raises(ProfileValidationError):
        validate_public_http_url(url)


@pytest.mark.parametrize("url", [
    "http://[::1]/v1",
    "http://[fc00::1]/v1",
    "http://[fe80::1]/v1",
    # NAT64 / 6to4 内嵌 IPv4，可借道访问私网
    "http://[64:ff9b::7f00:1]/v1",
    "http://[2002:7f00:1::]/v1",
])
def test_rejects_non_public_ipv6(url):
    with pytest.raises(ProfileValidationError):
        validate_public_http_url(url)


@pytest.mark.parametrize("url", [
    "ftp://1.1.1.1/v1",
    "file:///etc/passwd",
    "http://user:pass@1.1.1.1/v1",
    "http:///v1",
    "",
])
def test_rejects_invalid_forms(url):
    with pytest.raises(ProfileValidationError):
        validate_public_http_url(url)


@pytest.mark.parametrize("url,expected", [
    ("https://1.1.1.1/v1", "https://1.1.1.1/v1"),
    ("https://1.1.1.1/v1/", "https://1.1.1.1/v1"),
    ("http://8.8.8.8", "http://8.8.8.8"),
])
def test_accepts_public_ip_literals(url, expected):
    assert validate_public_http_url(url) == expected


def test_field_name_appears_in_message():
    with pytest.raises(ProfileValidationError, match="Base URL"):
        validate_public_http_url("http://127.0.0.1", field_name="Base URL")

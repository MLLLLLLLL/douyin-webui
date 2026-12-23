# coding=utf-8
"""URL validation shared by network download features."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit


_BLOCKED_HOSTS = frozenset({"localhost", "metadata.google.internal", "metadata"})
_DOWNLOAD_PORTS = frozenset({80, 443})


def _is_private_host(host: str) -> bool:
    """Return whether a literal host is not globally routable."""
    value = (host or "").strip().lower().rstrip(".")
    if not value or value in _BLOCKED_HOSTS or value.endswith(".localhost"):
        return True
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return not address.is_global


def _resolve_public_addresses(host: str, port: int) -> None:
    """Resolve every A/AAAA record and require all addresses to be public."""
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise ValueError("URL 主机名无法解析") from exc
    addresses = [record[4][0] for record in records]
    if not addresses:
        raise ValueError("URL 主机名无法解析")
    if any(_is_private_host(address) for address in addresses):
        raise ValueError("不允许访问内网或本机地址")


def validate_download_url(url: str) -> str:
    """Validate a public HTTP(S) URL before opening a network connection."""
    value = (url or "").strip()
    if not value:
        raise ValueError("下载链接不能为空")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError("下载链接格式无效") from exc
    scheme = (parts.scheme or "").lower()
    if scheme in {"", "file"}:
        raise ValueError("不允许的 URL 协议")
    if scheme not in {"http", "https"}:
        raise ValueError("仅支持 http/https 下载链接")
    if parts.username is not None or parts.password is not None:
        raise ValueError("下载链接不允许包含用户名或密码")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL 缺少主机名")
    if _is_private_host(host):
        raise ValueError("不允许访问内网或本机地址")
    effective_port = port or (443 if scheme == "https" else 80)
    if effective_port not in _DOWNLOAD_PORTS:
        raise ValueError("下载链接端口不在允许范围内")
    _resolve_public_addresses(host, effective_port)
    return value

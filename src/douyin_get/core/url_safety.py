# coding: utf-8
"""出站 URL 的 SSRF 防护。

规则本体放在 core（L0），因为使用方跨越多层：
- ``utils.llm_insights``（L1）拼出 chat/completions 地址后、发请求前；
- ``services.api_profiles``（L2）保存/读取 Profile 时静态校验，实际发请求前再校验一次（防 TOCTOU）；
- ``services.asr.providers``（L2）拼接云端识别地址时。

把这些规则留在 services 会让 utils 反向依赖 services；放在 core 则两边都是向下依赖。
services 侧用 ``services.api_profiles.security`` 把这里抛出的 ``OutboundUrlError``
翻译成领域异常 ``ProfileValidationError``。

规则：
- 仅允许 http/https，拒绝 userinfo（user:pass@）与空主机；
- 拒绝解析后指向环回、私网、链路本地、0.0.0.0、云元数据（169.254.169.254）的地址；
- 域名通过 socket.getaddrinfo 逐条解析，任一解析结果非公网即拒绝
  （DNS rebinding 的第一道防线；请求前各调用方还会再次校验）；
- 域名无法解析时放行：无法解析即无法建连，不存在 SSRF 危害，
  请求侧（连接超时兜底）会自然失败；
- 端口不做硬限制：出站连接由各调用方超时兜底，避免误伤
  第三方兼容端点使用的非常规端口（如 8000/8080 等公网服务）。
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit


class OutboundUrlError(ValueError):
    """出站地址被安全策略拒绝。消息面向用户，不含请求侧敏感细节。"""


# IPv4 不允许出站访问的地址段
_IPV4_BLOCKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),       # 本机/未指定（含 0.0.0.0）
    ipaddress.ip_network("10.0.0.0/8"),      # 私网
    ipaddress.ip_network("100.64.0.0/10"),   # 运营商级 NAT（RFC 6598；云环境常作内部地址）
    ipaddress.ip_network("127.0.0.0/8"),     # 环回
    ipaddress.ip_network("169.254.0.0/16"),  # 链路本地（含 169.254.169.254 元数据）
    ipaddress.ip_network("172.16.0.0/12"),   # 私网
    ipaddress.ip_network("192.0.0.0/24"),    # IETF 协议分配（含 192.0.0.8 等特殊用途）
    ipaddress.ip_network("192.0.2.0/24"),    # 文档示例
    ipaddress.ip_network("192.168.0.0/16"),  # 私网
    ipaddress.ip_network("198.51.100.0/24"), # 文档示例
    # 注：198.18.0.0/15（RFC 2544 基准测试段）**刻意不拒绝**——
    # 实测环境中该段会被 DNS/代理用作合成的公网地址，拒绝会误伤合法端点。
    ipaddress.ip_network("203.0.113.0/24"),  # 文档示例
    ipaddress.ip_network("224.0.0.0/4"),     # 组播
    ipaddress.ip_network("240.0.0.0/4"),     # 保留
)

# IPv6 不允许出站访问的地址段
_IPV6_BLOCKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("::/128"),          # 未指定
    ipaddress.ip_network("::1/128"),         # 环回
    ipaddress.ip_network("::/96"),           # IPv4 兼容（已废弃，可携带 IPv4）
    ipaddress.ip_network("64:ff9b::/96"),    # NAT64（内嵌 IPv4，可封装私网地址）
    ipaddress.ip_network("2001:db8::/32"),   # 文档示例
    ipaddress.ip_network("2002::/16"),       # 6to4（内嵌 IPv4）
    ipaddress.ip_network("fc00::/7"),        # 唯一本地（私网）
    ipaddress.ip_network("fe80::/10"),       # 链路本地
    ipaddress.ip_network("ff00::/8"),        # 组播
)


def _is_public_ip(raw: str) -> bool:
    """判断 IP 是否允许出站访问（IPv4-mapped IPv6 先还原为 IPv4 再判断）。"""
    try:
        addr: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(raw)
    except ValueError:
        return False  # 无法识别的地址一律视为不可信
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv6Address):
        return not any(addr in net for net in _IPV6_BLOCKS)
    return not any(addr in net for net in _IPV4_BLOCKS)


def _reject(message: str) -> OutboundUrlError:
    return OutboundUrlError(message)


def _resolve_dns_or_pass(host: str) -> None:
    """解析域名并核对所有结果为公网；解析失败放行（无法建连，无 SSRF 危害）。"""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return  # 域名不可解析：请求必然失败，由请求侧超时兜底
    if not infos:
        return
    for info in infos:
        raw_ip = info[4][0] if info[4] else ""
        if raw_ip and not _is_public_ip(raw_ip):
            raise _reject(f"Base URL 域名解析到不允许访问的地址: {raw_ip}")


def validate_public_http_url(url: Any, *, field_name: str = "Base URL") -> str:
    """校验出站 URL 必须为公网 http/https 地址，返回去尾部斜杠的规范化 URL。"""
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        raise _reject(f"{field_name} 不能为空")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"}:
        raise _reject(f"{field_name} 必须是 http/https 地址")
    host = parsed.hostname
    if not parsed.netloc or not host:
        raise _reject(f"{field_name} 缺少有效的主机名")
    if parsed.username is not None or parsed.password is not None:
        raise _reject(f"{field_name} 不允许包含用户名或密码")
    host = host.lower()
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        # IP 字面量：直接核对地址类型
        if not _is_public_ip(host):
            raise _reject(f"{field_name} 不允许指向内网/本机地址")
    else:
        if "%" in host and ":" in host:
            # IPv6 zone 标识（如 fe80::1%eth0）通常指向链路本地，公网 API 不应使用
            raise _reject(f"{field_name} 不允许使用带接口标识的地址")
        _resolve_dns_or_pass(host)
    return raw

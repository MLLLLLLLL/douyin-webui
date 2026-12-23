# coding: utf-8
"""从直播间 HTML script 标签中提取 FLV / HLS 拉流地址。

真实页面形态（已抓包确认，2026-08-07）::

    \\"flv_pull_url\\":{\\"FULL_HD1\\":\\"http://pull-flv-h13.douyincdn.com/stage/stream-40...\\",\\"HD1\\":...,\\"SD1\\":...,\\"SD2\\":...}

- 键名带一层 ``\\"`` 转义；
- 值是对象（清晰度 → URL 的映射），非字符串；
- 早期/降级页面也可能出现字符串值形态 ``\\"flv_pull_url\\":\\"http://...\\"``。

两个形态本模块均支持；解析失败返回空 dict（不抛异常，调用方降级）。
"""

from __future__ import annotations

import json
import re

# 提取顺序：flv 一次；hls 优先 map 键（页面标准形态），无则回退单数键
_EXTRACT_ORDER = (("flv_pull_url", "flv"), ("hls_pull_url_map", "hls"), ("hls_pull_url", "hls"))


def _unescape(raw: str) -> str:
    """反转义一层 JSON 字符串转义：\\" → "、\\\\ → \\（顺序不可颠倒）。"""
    return raw.replace('\\"', '"').replace("\\\\", "\\")


def _is_http_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def _parse_map(raw: str) -> dict:
    """将提取出的原始块解析为 {清晰度: url} 字典；失败返回空 dict。"""
    unesc = _unescape(raw)
    try:
        parsed = json.loads(unesc)
    except (json.JSONDecodeError, ValueError):
        return {}
    if isinstance(parsed, dict):
        # 对象形态的值同样只接受 http(s)：拉流地址会直接交给 ffmpeg，
        # 不能让页面内容引入 file:/concat: 之类可读本地文件的协议。
        return {
            str(key): value.strip()
            for key, value in parsed.items()
            if isinstance(value, str) and _is_http_url(value.strip())
        }
    if isinstance(parsed, str) and _is_http_url(parsed):
        return {"default": parsed}
    return {}


def _extract_one(script_text: str, key: str) -> dict:
    """提取单个键对应的拉流地址映射（对象块优先，字符串值兜底）。"""
    # 形态1：对象块 { "FULL_HD1": "url", ... }（容忍前导反斜杠与引号）
    m = re.search(
        re.escape(key) + r'\\?"?\s*:\s*(\{[^{}]*\})',
        script_text,
        re.DOTALL,
    )
    if m:
        parsed = _parse_map(m.group(1))
        if parsed:
            return parsed
    # 形态2：字符串值 "http://..."（低版本页面）
    m = re.search(re.escape(key) + r'\\?"?\s*:\s*\\?"([^"]+)', script_text)
    if m:
        raw = m.group(1)
        if raw.endswith("\\"):
            raw = raw[:-1]  # 尾部反斜杠属于收尾的 \"，不属于 URL
        try:
            # 补引号按 JSON 字符串解析，解开 \u0026 等转义
            url = json.loads('"' + raw + '"')
        except (json.JSONDecodeError, ValueError):
            url = raw
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return {"default": url}
    return {}


def extract_stream_urls(script_text: str) -> dict:
    """从 ``<script>`` 内的转义 JSON 文本提取拉流地址。

    返回::

        {"flv": {quality: url, ...}, "hls": {quality: url, ...}}

    任何解析失败都返回空 dict（不抛异常）。
    """
    result: dict = {"flv": {}, "hls": {}}
    for key, out in _EXTRACT_ORDER:
        if result[out]:
            continue  # 该容器已有结果，不再重复匹配
        parsed = _extract_one(script_text, key)
        if parsed:
            result[out] = parsed
    return result


def count_url_candidates(stream_urls: dict) -> int:
    """统计实际非空的拉流地址数量（flv + hls 全部清晰度）。"""
    total = 0
    for container in ("flv", "hls"):
        urls = stream_urls.get(container)
        if isinstance(urls, dict):
            total += sum(1 for v in urls.values() if v)
    return total


_QUALITY_PRIORITY = ["FULL_HD1", "HD1", "SD1", "SD2"]


def pick_best_url(stream_urls: dict) -> str:
    """从 ``extract_stream_urls`` 返回的 dict 中选出最佳拉流地址。

    规则：
    - FLV 优先；
    - 清晰度优先级 ``FULL_HD1 > HD1 > SD1 > SD2 > 任意``；
    - 无 FLV 回退 HLS；
    - 无可用地址返回空字符串。
    """
    for container in ("flv", "hls"):
        urls = stream_urls.get(container, {})
        if not urls:
            continue
        for q in _QUALITY_PRIORITY:
            if q in urls and urls[q]:
                return urls[q]
        # fallback: 任意第一个
        first = next((v for v in urls.values() if v), "")
        if first:
            return first
    return ""

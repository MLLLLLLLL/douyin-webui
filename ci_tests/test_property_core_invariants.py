# coding: utf-8
"""核心纯函数的属性测试。

覆盖历史修复暴露出的隐式不变量：枚举映射、文件名净化、WAV 分片、
日志游标、CSV 公式注入与出站地址分类。
"""

from __future__ import annotations

import re

import pytest
from hypothesis import given, settings, strategies as st

from douyin_get.core.url_safety import OutboundUrlError, _is_public_ip, validate_public_http_url
from dy_live.log_format import cursor_key, log_cursor, record_key, safe_csv_cell
from services.asr.pcm_chunk import BYTES_PER_SECOND, sentence_windows, split_pcm, strip_overlap
from utils.douyin_fields import gender_text
from utils.filename_safety import safe_component, safe_filename

_INVALID_WINDOWS_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')


# ——— 抖音 gender 枚举 ———

@settings(max_examples=150, deadline=None)
@given(st.integers(min_value=-1000, max_value=1000))
def test_gender_text_maps_only_known_enum_values(code):
    expected = {1: "男", 2: "女"}.get(code, "未知")
    assert gender_text(code) == expected


@pytest.mark.parametrize("value", [None, "", "abc", "1.5", [], {}])
def test_gender_text_non_numeric_is_unknown(value):
    assert gender_text(value) == "未知"


# ——— 文件名净化 ———

@given(st.text(max_size=60), st.integers(min_value=1, max_value=40))
@settings(max_examples=200, deadline=None)
def test_safe_component_is_bounded_clean_and_idempotent(value, max_length):
    result = safe_component(value, max_length=max_length)
    assert result
    assert len(result) <= max_length
    assert not _INVALID_WINDOWS_CHARS.search(result)
    assert result == result.rstrip(" ._")
    assert safe_component(result, max_length=max_length) == result


@given(st.text(max_size=80), st.integers(min_value=1, max_value=60))
@settings(max_examples=200, deadline=None)
def test_safe_filename_is_bounded_clean_and_idempotent(value, max_length):
    result = safe_filename(value, max_length=max_length)
    assert result
    assert len(result) <= max_length
    assert not _INVALID_WINDOWS_CHARS.search(result)
    assert safe_filename(result, max_length=max_length) == result


@pytest.mark.parametrize("value", ["CON", "con.txt", "NUL", "COM1.log", "LPT9"])
def test_windows_reserved_names_are_escaped(value):
    result = safe_filename(value)
    stem = result.rsplit(".", 1)[0]
    assert not re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", stem)


# ——— WAV 分片 ———

@settings(max_examples=150, deadline=None)
@given(
    pcm_len=st.integers(min_value=1, max_value=BYTES_PER_SECOND * 120),
    chunk_sec=st.floats(min_value=2, max_value=600, allow_nan=False, allow_infinity=False),
    overlap_sec=st.floats(min_value=0, max_value=1.5, allow_nan=False, allow_infinity=False),
)
def test_split_pcm_covers_input_exactly(pcm_len, chunk_sec, overlap_sec):
    pcm = b"\0" * pcm_len
    chunks = split_pcm(pcm, chunk_sec, overlap_sec)
    chunk_bytes = int(chunk_sec * BYTES_PER_SECOND)
    overlap_bytes = int(overlap_sec * BYTES_PER_SECOND)
    step = chunk_bytes - overlap_bytes

    assert chunks
    assert chunks[0][0] == 0.0
    assert all(piece for _, piece in chunks)
    assert all(len(piece) <= chunk_bytes for _, piece in chunks)

    starts = [int(round(start * BYTES_PER_SECOND)) for start, _ in chunks]
    assert starts == sorted(starts)
    assert all(b - a == step for a, b in zip(starts, starts[1:]))
    assert starts[-1] + len(chunks[-1][1]) == pcm_len


@pytest.mark.parametrize(
    "chunk_sec,overlap_sec",
    [(0, 0), (-1, 0), (0.5, 0.5), (1, 1), (1, 2), (1, -0.5)],
)
def test_split_pcm_rejects_non_positive_step(chunk_sec, overlap_sec):
    # 回归：step <= 0 时旧实现会在 while 循环里原地打转。
    with pytest.raises(ValueError):
        split_pcm(b"\0" * 100, chunk_sec, overlap_sec)


@settings(max_examples=150, deadline=None)
@given(st.text(max_size=150), st.floats(-10, 10), st.floats(0, 20))
def test_sentence_windows_are_monotonic_and_bounded(text, start, span):
    end = start + span
    windows = list(sentence_windows(text, start, end))
    if not windows:
        assert not text.strip()
        return
    cursor = start
    upper = max(end, start + 0.001)
    for window_start, window_end, part in windows:
        assert part and part == part.strip()
        assert window_start >= start - 1e-9
        assert window_start >= cursor - 1e-9
        assert window_end >= window_start - 1e-9
        assert window_end <= upper + 1e-9
        cursor = window_end


@given(st.text(max_size=60), st.text(max_size=60))
@settings(max_examples=200, deadline=None)
def test_strip_overlap_returns_suffix(previous, text):
    result = strip_overlap(previous, text)
    assert len(result) <= len(text)
    if result:
        assert text.endswith(result)


# ——— 日志、CSV 与游标 ———

@given(st.text(max_size=100))
@settings(max_examples=200, deadline=None)
def test_safe_csv_cell_escapes_formula_exactly_once(value):
    result = safe_csv_cell(value)
    expects_escape = value.lstrip().startswith(("=", "+", "-", "@"))
    if expects_escape:
        assert result == "'" + value
    else:
        assert result == value
    assert safe_csv_cell(result) == result


@given(
    st.text(max_size=40).filter(lambda value: "|" not in value),
    st.text(max_size=40).filter(lambda value: "|" not in value),
)
@settings(max_examples=150, deadline=None)
def test_cursor_roundtrips_pipe_free_ids(timestamp, entry_id):
    record = {"timestamp": timestamp, "entry_id": entry_id}
    cursor = log_cursor(record)
    if timestamp and entry_id:
        assert cursor_key(cursor) == (timestamp, entry_id)
        assert record_key(record) == (timestamp, entry_id)
    else:
        assert cursor_key(cursor) is None


# ——— 出站地址安全 ———

@pytest.mark.parametrize(
    "raw",
    [
        "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
        "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1",
        "2001:db8::1", "64:ff9b::10.0.0.1",
    ],
)
def test_dangerous_ip_literals_are_not_public(raw):
    assert _is_public_ip(raw) is False


@pytest.mark.parametrize("raw", ["8.8.8.8", "1.1.1.1", "2001:4860:4860::8888"])
def test_public_ip_literals_are_allowed(raw):
    assert _is_public_ip(raw) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/v1",
        "http://10.0.0.1/v1",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/v1",
        "ftp://8.8.8.8/v1",
        "https://user:pass@8.8.8.8/v1",
        "https:///v1",
    ],
)
def test_validate_public_http_url_rejects_unsafe_targets(url):
    with pytest.raises(OutboundUrlError):
        validate_public_http_url(url)


def test_validate_public_http_url_normalizes_trailing_slash():
    assert validate_public_http_url("https://8.8.8.8/v1/") == "https://8.8.8.8/v1"

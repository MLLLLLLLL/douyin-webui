# coding: utf-8
"""精转合并匹配的属性测试。

优化后的区间索引实现必须与原始「全量扫描 + 贪心」逐项等价：
同样的粗转/精转区间序列得到同样的匹配下标（包括相同 IoU 时的取首条规则）。
"""

from __future__ import annotations

from hypothesis import given, settings, strategies as st

from services.asr.merger import TranscriptMerger, _IntervalIndex


def reference_iou(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter_start = max(a[0], b[0])
    inter_end = min(a[1], b[1])
    inter = max(0, inter_end - inter_start)
    union = max(a[1] - a[0], b[1] - b[0])
    return inter / union if union > 0 else 0


def reference_match(
    voice_intervals: list[tuple[float, float]],
    final_intervals: list[tuple[float, float]],
) -> list[int]:
    used = [False] * len(final_intervals)
    matches: list[int] = []
    for v_start, v_end in voice_intervals:
        best_idx = -1
        best_iou = 0.3
        for fi, (fs, fe) in enumerate(final_intervals):
            if used[fi]:
                continue
            iou = reference_iou((v_start, v_end), (fs, fe))
            if iou > best_iou:
                best_iou = iou
                best_idx = fi
        if best_idx >= 0:
            used[best_idx] = True
        matches.append(best_idx)
    return matches


continuous_start = st.floats(min_value=-50, max_value=50, allow_nan=False, allow_infinity=False)
continuous_duration = st.floats(min_value=0, max_value=30, allow_nan=False, allow_infinity=False)
continuous_pair = st.tuples(continuous_start, continuous_duration)

# 小整数网格能稳定制造相同的 IoU 与端点相接，覆盖并列时的取首条规则。
grid_interval = st.tuples(
    st.integers(min_value=-2, max_value=5),
    st.integers(min_value=-2, max_value=5),
).map(lambda pair: (float(min(pair)), float(max(pair))))


def _intervals(pairs: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(start, start + duration) for start, duration in pairs]


@settings(max_examples=200, deadline=None)
@given(finals=st.lists(continuous_pair, max_size=12), voices=st.lists(continuous_pair, max_size=12))
def test_matcher_matches_full_scan_on_continuous_inputs(finals, voices):
    final_intervals = _intervals(finals)
    voice_intervals = _intervals(voices)
    assert TranscriptMerger._match_intervals(voice_intervals, final_intervals) == reference_match(
        voice_intervals, final_intervals
    )


@settings(max_examples=300, deadline=None)
@given(finals=st.lists(grid_interval, max_size=12), voices=st.lists(grid_interval, max_size=12))
def test_matcher_matches_full_scan_on_ties(finals, voices):
    assert TranscriptMerger._match_intervals(voices, finals) == reference_match(voices, finals)


@settings(max_examples=200, deadline=None)
@given(finals=st.lists(grid_interval, max_size=12), query=grid_interval)
def test_interval_index_returns_every_strict_overlap(finals, query):
    got = set(_IntervalIndex(finals).overlapping(*query))
    q_start, q_end = query
    for index, (f_start, f_end) in enumerate(finals):
        if max(q_start, f_start) < min(q_end, f_end):
            assert index in got


def test_empty_final_intervals_never_match():
    assert TranscriptMerger._match_intervals([(0.0, 2.0)], []) == [-1]


def test_equal_iou_prefers_earlier_final_segment():
    # 两个精转段与同一条粗转的 IoU 完全相同；原始扫描取下标更小的一条。
    voice = [(0.0, 2.0)]
    finals = [(0.0, 2.0), (0.0, 2.0)]
    assert TranscriptMerger._match_intervals(voice, finals) == [0]

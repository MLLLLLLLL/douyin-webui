# coding: utf-8
"""所有导出器的 CSV/XLSX 公式注入防护必须语义一致且幂等。"""

from __future__ import annotations

from hypothesis import given, settings, strategies as st

from dy_live.log_format import safe_csv_cell
from services.collect.services.storage import StorageManager
from services.collect.thread_export import _csv_cell
from services.transcribe.exporters import _csv_guard
from utils.data_util import _xlsx_cell_safe

_GUARDS = (
    StorageManager._csv_safe_value,
    _xlsx_cell_safe,
    _csv_cell,
    _csv_guard,
    safe_csv_cell,
)


@settings(max_examples=200, deadline=None)
@given(
    leading=st.text(alphabet=" \t\r\n", max_size=6),
    marker=st.sampled_from(["=", "+", "-", "@"]),
    tail=st.text(max_size=20),
)
def test_all_guards_escape_formulas_after_leading_whitespace(leading, marker, tail):
    value = leading + marker + tail
    for guard in _GUARDS:
        guarded = guard(value)
        assert guarded.startswith("'"), (guard, value, guarded)
        assert guard(guarded) == guarded


@settings(max_examples=200, deadline=None)
@given(st.text(max_size=40))
def test_all_guards_are_idempotent(value):
    for guard in _GUARDS:
        guarded = guard(value)
        assert guard(guarded) == guarded

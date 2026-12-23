# coding: utf-8
"""XLSX 实际落格公式防护：危险文本必须以文本单元格存储。"""

from __future__ import annotations

import openpyxl

from utils.data_util import save_to_xlsx


def test_formula_like_fields_are_stored_as_text(tmp_path):
    out = tmp_path / "out.xlsx"
    rows = [{
        "work_id": "12345",
        "title": '=HYPERLINK("http://evil","click")',
        "desc": "+SUM(1,1)",
        "nickname": "-1+1",
        "work_url": "@import",
        "work_type": "视频",
    }]

    save_to_xlsx(rows, str(out))

    ws = openpyxl.load_workbook(out).active
    header = [cell.value for cell in ws[1]]
    data = [cell.value for cell in ws[2]]
    index = {name: position for position, name in enumerate(header)}

    assert data[index["作品标题"]] == '\'=HYPERLINK("http://evil","click")'
    assert data[index["描述"]] == "'+SUM(1,1)"
    assert data[index["昵称"]] == "'-1+1"
    assert data[index["作品url"]] == "'@import"
    assert data[index["作品id"]] == "12345"
    assert data[index["作品类型"]] == "视频"


def test_no_formula_nodes_remain(tmp_path):
    out = tmp_path / "out.xlsx"
    save_to_xlsx([{"title": "=1+1", "desc": "正常描述", "work_id": "1"}], str(out))

    ws = openpyxl.load_workbook(out).active
    for row in ws.iter_rows():
        for cell in row:
            assert cell.data_type != "f"

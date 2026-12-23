# coding=utf-8
"""抖音 API 字段的语义归一。

抖音返回的枚举字段是数字，落库与导出需要稳定的中文文本。
本模块是这些映射的唯一权威来源，其他位置不得自行实现同义映射。
"""

from __future__ import annotations


def gender_text(value: object) -> str:
    """把抖音 gender 枚举转为展示文本。

    抖音协议：0=未知、1=男、2=女。缺失、`None` 与非数字值一律视为未知。
    """
    try:
        code = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "未知"
    return {1: "男", 2: "女"}.get(code, "未知")

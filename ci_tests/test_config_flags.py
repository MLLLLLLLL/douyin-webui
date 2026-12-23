# coding=utf-8
"""环境变量开关的解析回归用例。

每个开关只允许一处解析实现，大小写与空白不应改变结论。
"""

from __future__ import annotations

import pytest

from services.history_db import history_audit_disabled

_ENV = "DOUYIN_GET_DISABLE_HISTORY_AUDIT"


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "True", "yes", "on", " 1 "])
def test_history_audit_disabled_accepts_truthy(monkeypatch, raw):
    monkeypatch.setenv(_ENV, raw)
    assert history_audit_disabled() is True


@pytest.mark.parametrize("raw", ["", "0", "false", "no", "off", "maybe"])
def test_history_audit_disabled_defaults_to_writing(monkeypatch, raw):
    """只有明确真值才跳过审计，其余取值都必须照常写入。"""
    monkeypatch.setenv(_ENV, raw)
    assert history_audit_disabled() is False


def test_history_audit_disabled_when_unset(monkeypatch):
    monkeypatch.delenv(_ENV, raising=False)
    assert history_audit_disabled() is False

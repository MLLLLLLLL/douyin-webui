# coding=utf-8
"""输出目录沙箱开关的回归用例。

`DOUYIN_GET_OUTPUT_DIR_SANDBOX` 的解析只有 utils.output_dir.output_sandbox_enabled 一处；
Web 采集输出默认沙箱开启，直播录制默认允许任意本地目录，差异由 default 参数显式表达。
"""

from __future__ import annotations

import pytest

from utils.output_dir import output_sandbox_enabled

_ENV = "DOUYIN_GET_OUTPUT_DIR_SANDBOX"


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on"])
def test_explicit_truthy_enables_sandbox(monkeypatch, raw):
    monkeypatch.setenv(_ENV, raw)
    assert output_sandbox_enabled() is True
    assert output_sandbox_enabled(default=False) is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off"])
def test_explicit_falsey_disables_sandbox(monkeypatch, raw):
    monkeypatch.setenv(_ENV, raw)
    assert output_sandbox_enabled() is False
    assert output_sandbox_enabled(default=False) is False


def test_unset_uses_caller_default(monkeypatch):
    """未设置时回退到调用方默认：Web 侧开启、直播录制关闭。"""
    monkeypatch.delenv(_ENV, raising=False)
    assert output_sandbox_enabled() is True
    assert output_sandbox_enabled(default=False) is False


@pytest.mark.parametrize("raw", ["", "  ", "maybe", "enabled"])
def test_unknown_value_falls_back_to_caller_default(monkeypatch, raw):
    """拼写错误不得静默改变安全边界，一律回退到调用方默认。"""
    monkeypatch.setenv(_ENV, raw)
    assert output_sandbox_enabled() is True
    assert output_sandbox_enabled(default=False) is False


def test_live_record_dir_follows_same_parser(monkeypatch, tmp_path):
    """直播录制目录复用同一解析实现，未设置时保持允许任意本地目录。"""
    from dy_live import server

    runtime = tmp_path / "runtime"
    monkeypatch.setattr("dy_live.inputs.get_runtime_root", lambda: runtime)
    outside = tmp_path / "outside"
    outside.mkdir()

    monkeypatch.delenv(_ENV, raising=False)
    assert server._resolve_record_dir(str(outside)) == str(outside.resolve())

    monkeypatch.setenv(_ENV, "1")
    with pytest.raises(ValueError):
        server._resolve_record_dir(str(outside))

    monkeypatch.setenv(_ENV, "0")
    assert server._resolve_record_dir(str(outside)) == str(outside.resolve())


def test_unc_is_always_rejected(monkeypatch, tmp_path):
    """UNC 路径在任何开关取值下都拒绝，避免凭据泄露。"""
    from dy_live import server

    monkeypatch.setattr("dy_live.inputs.get_runtime_root", lambda: tmp_path / "runtime")
    monkeypatch.setenv(_ENV, "0")
    with pytest.raises(ValueError):
        server._resolve_record_dir(r"\\server\share\recordings")

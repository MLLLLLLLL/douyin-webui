# coding=utf-8
"""T4：PyExecJS 没有 ExecError；签名 JS 加载失败必须降级为 warning 而不是 AttributeError。"""
from __future__ import annotations

from pathlib import Path

import execjs

from services.collect import api as api_mod
from services.collect.services import base_service


def test_execjs_exports_error_but_not_execerror():
    assert hasattr(execjs, "Error")
    assert issubclass(execjs.RuntimeUnavailableError, execjs.Error)
    assert not hasattr(execjs, "ExecError")


def test_sources_do_not_reference_execjs_execerror():
    for module in (api_mod, base_service):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "execjs.ExecError" not in source, module.__file__


def _runtime_unavailable(_source):
    raise execjs.RuntimeUnavailableError("Could not find an available JavaScript runtime.")


def _no_javascript_runtime(monkeypatch):
    monkeypatch.setattr(base_service, "_COMPILED_SIGN_JS", {})
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(execjs, "compile", _runtime_unavailable)


def test_compiled_sign_js_degrades_to_none_when_runtime_unavailable(monkeypatch):
    _no_javascript_runtime(monkeypatch)

    # 修复前：AttributeError: module 'execjs' has no attribute 'ExecError'
    assert base_service._get_compiled_sign_js() is None


def test_douyin_api_constructs_without_js_runtime(monkeypatch):
    _no_javascript_runtime(monkeypatch)

    api = api_mod.DouyinAPI("")

    assert api._sign_js is None

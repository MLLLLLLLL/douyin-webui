# coding: utf-8
"""T4 回归：LlmConfig 的 repr/str 不得包含 API Key。"""

from __future__ import annotations

from utils.llm_insights import LlmConfig

_SECRET = "sk-test-super-secret-do-not-print"


def _cfg() -> LlmConfig:
    return LlmConfig("https://api.example.com/v1", _SECRET, "gpt-test", 30.0, "p1", "示例")


def test_repr_str_and_format_hide_api_key():
    cfg = _cfg()
    assert _SECRET not in repr(cfg)
    assert _SECRET not in str(cfg)
    assert _SECRET not in f"{cfg}"
    assert "api_key" not in repr(cfg)


def test_api_key_still_accessible_and_positional_order_unchanged():
    cfg = _cfg()
    assert cfg.api_key == _SECRET
    assert cfg.base_url == "https://api.example.com/v1"
    assert cfg.model == "gpt-test"
    assert cfg.timeout == 30.0
    assert cfg.profile_id == "p1"
    assert cfg.display_name == "示例"

# coding: utf-8
"""T1 回归：source_resolver 的 TRANSCRIBE_ALLOWED_ROOTS 解析与本地路径来源不再抛 NameError。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from services.transcribe import source_resolver as sr
from services.transcribe.models import SourceNotFoundError


def test_allowed_roots_empty_without_env(monkeypatch):
    monkeypatch.delenv("TRANSCRIBE_ALLOWED_ROOTS", raising=False)
    assert sr._allowed_roots() == []


def test_allowed_roots_blank_env_is_empty(monkeypatch):
    monkeypatch.setenv("TRANSCRIBE_ALLOWED_ROOTS", f"  {os.pathsep}\t")
    assert sr._allowed_roots() == []


def test_allowed_roots_splits_on_pathsep_and_resolves(monkeypatch, tmp_path):
    first = tmp_path / "media"
    second = tmp_path / "archive"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("TRANSCRIBE_ALLOWED_ROOTS", os.pathsep.join([str(first), f"  {second}  "]))
    assert sr._allowed_roots() == [first.resolve(), second.resolve()]


def test_is_under_handles_inside_outside_and_root_itself(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    assert sr._is_under(root / "a" / "b.mp4", root) is True
    assert sr._is_under(tmp_path / "other" / "b.mp4", root) is False
    assert sr._is_under(root, root) is True


def test_resolve_source_path_with_allowed_roots(monkeypatch, tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    inside = allowed / "clip.mp3"
    inside.write_bytes(b"x")
    outside = tmp_path / "clip.mp3"
    outside.write_bytes(b"x")
    monkeypatch.setenv("TRANSCRIBE_ALLOWED_ROOTS", str(allowed))
    monkeypatch.setattr(sr, "probe_media", lambda p: {"duration": 1.0, "size": 1})

    result = sr.resolve_source({"type": "path", "path": str(inside)})
    assert Path(result["resolved_path"]) == inside.resolve()
    assert result["display_name"] == "clip.mp3"

    with pytest.raises(SourceNotFoundError, match="TRANSCRIBE_ALLOWED_ROOTS"):
        sr.resolve_source({"type": "path", "path": str(outside)})


def test_resolve_source_path_sandbox_no_longer_raises_name_error(monkeypatch, tmp_path):
    """回归：未配置 TRANSCRIBE_ALLOWED_ROOTS 且沙箱开启时，datas/ 之外的路径应是 SourceNotFoundError 而非 NameError。"""
    monkeypatch.delenv("TRANSCRIBE_ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "1")
    monkeypatch.setattr(sr, "get_runtime_root", lambda: tmp_path / "runtime")
    outside = tmp_path / "clip.mp3"
    outside.write_bytes(b"x")
    with pytest.raises(SourceNotFoundError, match="datas/"):
        sr.resolve_source({"type": "path", "path": str(outside)})


def test_resolve_source_path_inside_datas_when_sandbox_on(monkeypatch, tmp_path):
    monkeypatch.delenv("TRANSCRIBE_ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "1")
    runtime = tmp_path / "runtime"
    media = runtime / "datas" / "clip.mp3"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x")
    monkeypatch.setattr(sr, "get_runtime_root", lambda: runtime)
    monkeypatch.setattr(sr, "probe_media", lambda p: {"duration": 2.0, "size": 1})
    result = sr.resolve_source({"type": "path", "path": str(media)})
    assert result["display_name"] == "clip.mp3"
    assert result["media_duration_sec"] == 2.0

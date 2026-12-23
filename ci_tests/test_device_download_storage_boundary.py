"""Public output paths must never overwrite the internal completed-media ledger."""
from pathlib import Path

import pytest
from fastapi import HTTPException

from utils import app_paths, download_settings, output_dir


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize("child", ["", "nested"])
def test_internal_index_directory_is_not_a_public_output(tmp_path, monkeypatch, sandbox, child):
    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: tmp_path)
    target = tmp_path / ".device-downloads" / child
    with pytest.raises(HTTPException) as caught:
        output_dir.resolve_output_dir(str(target), allowed_root=tmp_path, sandbox=sandbox)
    assert caught.value.status_code == 422
    assert not target.exists()


def test_legacy_setting_cannot_export_over_internal_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: tmp_path)
    monkeypatch.setenv("DOUYIN_GET_OUTPUT_DIR_SANDBOX", "0")
    internal = tmp_path / ".device-downloads"
    internal.mkdir()
    ledger = internal / "media-index.jsonl"
    ledger.write_text("trusted sentinel", encoding="utf-8")
    monkeypatch.setattr(download_settings, "_load", lambda: {"download_dir": str(internal)})
    with pytest.raises(HTTPException):
        download_settings.write_export_file("media-index.jsonl", "replacement")
    assert ledger.read_text(encoding="utf-8") == "trusted sentinel"


def test_resolved_alias_to_internal_storage_is_denied(tmp_path, monkeypatch):
    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: tmp_path)
    internal = tmp_path / ".device-downloads"
    internal.mkdir()
    alias = tmp_path / "public-alias"
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == alias:
            return internal
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(HTTPException) as caught:
        output_dir.resolve_output_dir(str(alias), allowed_root=tmp_path, sandbox=False)
    assert caught.value.status_code == 422
    assert not alias.exists()


@pytest.mark.parametrize("relative", ["datas/monitor_states.json", "datas/monitor_states.json.tmp",
                                      "datas/transcribe/workflows/manifest.json", "datas/device_downloads/pack.zip"])
def test_media_source_records_are_not_public_export_targets(tmp_path, monkeypatch, relative):
    monkeypatch.setattr(app_paths, "get_runtime_root", lambda: tmp_path)
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("original", encoding="utf-8")
    monkeypatch.setattr(download_settings, "get_download_dir", lambda: str(target.parent))
    with pytest.raises(HTTPException):
        download_settings.write_export_file(target.name, "replacement")
    assert target.read_text(encoding="utf-8") == "original"

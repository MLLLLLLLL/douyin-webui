from __future__ import annotations

from services.collect import export_adapter
from services.collect.field_config import CollectConfig


def test_unified_export_writes_csv_to_the_requested_directory(tmp_path, monkeypatch):
    seen: list[str | None] = []

    class FakeStorage:
        def save(self, payload):
            return {"csv": len(payload), "db": 0}

    class FakeVideoService:
        def __init__(self, sec_uid, cookie):
            seen.append(CollectConfig().get_runtime_csv_root())
            self.storage = FakeStorage()

    monkeypatch.setattr(export_adapter, "VideoService", FakeVideoService)
    result = export_adapter.export_current_work_infos(
        [{"user_url": "https://www.douyin.com/user/SEC", "work_id": "1"}],
        output_dir=str(tmp_path),
    )

    assert result == {"csv": 1, "db": 0}
    assert seen == [str(tmp_path)]
    assert CollectConfig().get_runtime_csv_root() is None


def test_profile_export_also_uses_and_clears_the_requested_directory(tmp_path, monkeypatch):
    seen: list[str | None] = []

    class FakeStorage:
        def save(self, payload):
            return {"csv": 1, "db": 0}

    class FakeProfileService:
        def __init__(self, sec_uid, cookie):
            seen.append(CollectConfig().get_runtime_csv_root())
            self.storage = FakeStorage()

    monkeypatch.setattr(export_adapter, "ProfileService", FakeProfileService)
    result = export_adapter.export_profile_from_current_user(
        {"sec_uid": "SEC", "nickname": "作者"},
        output_dir=str(tmp_path),
    )

    assert result == {"csv": 1, "db": 0}
    assert seen == [str(tmp_path)]
    assert CollectConfig().get_runtime_csv_root() is None

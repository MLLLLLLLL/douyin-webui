"""设备下载边界：运行目录命名不能误排媒体，旧时间戳仍能打包。"""

import os
import time
import zipfile
from pathlib import Path

import pytest

from services.device_downloads import DeviceDownloads
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_models import TranscribeWorkflow, WorkflowManifestItem
from services.transcribe.workflow_store import WorkflowStore
from utils.media_catalog import register_media_file


def _media(path, *, modified=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"complete video")
    stamp = time.time() - 60 if modified is None else modified
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def download_manager(tmp_path, monkeypatch):
    def build(runtime):
        monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(runtime))
        monkeypatch.delenv("TRANSCRIBE_ALLOWED_ROOTS", raising=False)
        workflows = WorkflowStore(runtime / "datas" / "workflows")
        tasks = TranscribeTaskStore(runtime / "datas" / "transcribe")
        return DeviceDownloads(lambda: workflows, lambda: tasks), workflows
    return build


@pytest.mark.parametrize("ancestor", [".config", "temp_workspace", "chunk_workspace", "workspace.tmp"])
@pytest.mark.parametrize("registered", [False, True])
def test_runtime_ancestor_names_do_not_hide_completed_media(
    tmp_path, download_manager, ancestor, registered,
):
    runtime = tmp_path / ancestor / "runtime"
    manager, _ = download_manager(runtime)
    path = _media(runtime / "datas" / "media_datas" / "finished.mp4")
    if registered:
        assert register_media_file(path)

    items = list(manager.catalog().values())

    assert [item.path for item in items] == [path]
    assert manager.media_response(items[0].id).path == path


@pytest.mark.parametrize("source", ["workflow", "registered"])
@pytest.mark.parametrize("root_name", [".chosen", "temp_customer"])
def test_authorized_custom_root_names_do_not_hide_completed_media(
    tmp_path, download_manager, source, root_name,
):
    manager, workflows = download_manager(tmp_path / "runtime")
    root = tmp_path / root_name
    path = _media(root / "finished" / "clip.mp4")
    if source == "registered":
        assert register_media_file(path)
    else:
        workflows.create_workflow(TranscribeWorkflow(
            workflow_id="completed", source_type="single_work",
            source_url="https://example.invalid/video/1", download_dir=str(root),
        ))
        workflows.upsert_manifest_item("completed", WorkflowManifestItem(
            item_id="item1", status="downloaded", relative_path="finished/clip.mp4",
        ))

    assert [item.path for item in manager.catalog().values()] == [path]


def test_unindexed_temporary_members_below_media_root_stay_hidden(tmp_path, download_manager):
    manager, _ = download_manager(tmp_path / "runtime")
    root = tmp_path / "runtime" / "datas" / "media_datas"
    expected = _media(root / "finished" / "clip.mp4")
    for relative in ("temp_pending/clip.mp4", "chunk_pending/clip.mp4", ".pending/clip.mp4",
                     "pending.tmp/clip.mp4", "temp_clip.mp4", "chunk_clip.mp4", "clip.mp4.part"):
        _media(root / relative)

    assert [item.path for item in manager.catalog().values()] == [expected]


def test_archive_accepts_media_timestamp_before_zip_epoch(tmp_path, download_manager):
    manager, _ = download_manager(tmp_path / "runtime")
    path = _media(tmp_path / "runtime" / "datas" / "media_datas" / "old.mp4", modified=1)
    item = next(iter(manager.catalog().values()))

    archive = manager.create_archive([item.id])

    response = manager.archive_response(archive["download_url"].rsplit("/", 1)[-1])
    with zipfile.ZipFile(response.path) as pack:
        assert pack.read("old.mp4") == path.read_bytes()
        assert pack.getinfo("old.mp4").date_time[0] == 1980
    assert not list(Path(response.path).parent.glob("*.part"))

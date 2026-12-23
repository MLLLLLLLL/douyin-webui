from __future__ import annotations

from types import SimpleNamespace

from services.transcribe.workflow_runner import WorkflowRunner


def _runner(tmp_path):
    runner = WorkflowRunner.__new__(WorkflowRunner)
    runner.task_store = SimpleNamespace(root=tmp_path / "tasks")
    return runner


def test_finished_child_transcripts_are_mirrored_next_to_media(tmp_path):
    runner = _runner(tmp_path)
    workflow = SimpleNamespace(download_dir=str(tmp_path / "workflow"))
    item = SimpleNamespace(relative_path="media_datas/作者/标题_123/video.mp4")
    task = SimpleNamespace(task_id="t_child")

    media = tmp_path / "workflow" / item.relative_path
    media.parent.mkdir(parents=True)
    media.write_bytes(b"video")
    task_dir = tmp_path / "tasks" / task.task_id
    task_dir.mkdir(parents=True)
    for fmt in ("md", "csv", "srt", "txt"):
        (task_dir / f"transcript.{fmt}").write_text(fmt, encoding="utf-8")

    runner._mirror_child_transcripts(workflow, item, task)

    assert {path.name for path in media.parent.iterdir()} == {
        "video.mp4", "transcript.md", "transcript.csv", "transcript.srt", "transcript.txt",
    }
    assert (media.parent / "transcript.md").read_text(encoding="utf-8") == "md"


def test_missing_child_transcripts_are_ignored(tmp_path):
    runner = _runner(tmp_path)
    workflow = SimpleNamespace(download_dir=str(tmp_path / "workflow"))
    item = SimpleNamespace(relative_path="media_datas/作者/标题_123/video.mp4")
    task = SimpleNamespace(task_id="t_child")

    media = tmp_path / "workflow" / item.relative_path
    media.parent.mkdir(parents=True)
    media.write_bytes(b"video")

    runner._mirror_child_transcripts(workflow, item, task)

    assert {path.name for path in media.parent.iterdir()} == {"video.mp4"}

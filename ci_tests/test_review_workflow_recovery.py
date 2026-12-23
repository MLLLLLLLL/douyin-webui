"""Durable budget reservations survive child creation crashes."""

from unittest.mock import Mock

import pytest

from services.transcribe.models import TranscribeTask
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_models import TranscribeWorkflow, WorkflowManifestItem
from services.transcribe.workflow_runner import WorkflowRunner
from services.transcribe.workflow_store import WorkflowStore


@pytest.mark.parametrize("cost_checkpoint", [0.0, 1.0])
@pytest.mark.parametrize("task_exists", [False, True])
def test_workflow_resume_is_idempotent(tmp_path, cost_checkpoint, task_exists):
    media = tmp_path / "downloads" / "media_datas" / "a.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"media")
    workflows = WorkflowStore(root=tmp_path / "workflows")
    tasks = TranscribeTaskStore(root=tmp_path / "tasks")
    workflow = TranscribeWorkflow(
        workflow_id="w_recovery", source_type="single_work", source_url="https://www.douyin.com/video/1",
        download_dir=str(media.parent.parent), requested_engine="mimo_asr", max_cloud_files=1,
        max_estimated_cost=1.0, model_snapshot={"estimated_cost_per_minute": 1.0},
        estimated_cloud_cost=cost_checkpoint,
    )
    workflows.create_workflow(workflow)
    item = WorkflowManifestItem(item_id="first", status="downloaded", relative_path="media_datas/a.mp4",
                                duration_sec=60, size_bytes=5, child_task_id="reserved", child_status="pending")
    workflows.upsert_manifest_item(workflow.workflow_id, item)
    if task_exists:
        tasks.create_task(TranscribeTask(task_id="reserved", status="pending"))
    worker = Mock()
    runner = WorkflowRunner(workflows, tasks, worker, adapter=None)
    for _ in range(2):
        assert runner._create_child_task(workflow, item) == "reserved"
    assert tasks.get_task("reserved") is not None
    assert workflows.get_manifest_item(workflow.workflow_id, "first").child_task_id == "reserved"
    # An admission check also reconciles a crash before the cost checkpoint.
    assert runner._within_cloud_budget(workflow, item)
    assert workflows.get_workflow(workflow.workflow_id).estimated_cloud_cost == 1.0
    second = WorkflowManifestItem(item_id="second", status="downloaded", relative_path="media_datas/a.mp4", duration_sec=60)
    workflows.upsert_manifest_item(workflow.workflow_id, second)
    assert runner._create_child_task(workflow, second) is None
    assert workflows.get_manifest_item(workflow.workflow_id, "second").error_code == "cloud_batch_limit_reached"
    workflows.update(workflow.workflow_id, max_cloud_files=0)
    assert runner._create_child_task(workflow, second) is None
    assert workflows.get_manifest_item(workflow.workflow_id, "second").error_code == "cloud_budget_exceeded"

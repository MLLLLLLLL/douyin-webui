# coding: utf-8
"""工作流聚合：skipped 不应把正常完成误判为 partial_failed。"""

from __future__ import annotations

from services.transcribe.models import TranscribeTask
from services.transcribe.store import TranscribeTaskStore
from services.transcribe.workflow_models import (
    ManifestItemStatus,
    TranscribeWorkflow,
    WorkflowManifestItem,
)
from services.transcribe.workflow_runner import WorkflowRunner
from services.transcribe.workflow_store import WorkflowStore


def _runner(tmp_path):
    workflow_store = WorkflowStore(root=tmp_path / "workflows")
    task_store = TranscribeTaskStore(root=tmp_path / "tasks")
    workflow = TranscribeWorkflow(
        workflow_id="w1",
        source_type="user_home",
        source_url="https://www.douyin.com/user/x",
        download_dir=str(tmp_path / "downloads"),
        requested_engine="sherpa",
    )
    workflow_store.create_workflow(workflow)
    runner = WorkflowRunner(workflow_store, task_store, object(), object())
    return runner, workflow_store, task_store


def _add_done_child(task_store, task_id="t1"):
    task_store.create_task(TranscribeTask(task_id=task_id, status="pending"))
    task_store.update(task_id, status="done")


def test_skipped_items_do_not_turn_success_into_partial_failed(tmp_path):
    runner, workflow_store, task_store = _runner(tmp_path)
    _add_done_child(task_store)
    workflow_store.bulk_upsert_manifest_items("w1", [
        WorkflowManifestItem(
            item_id="1", aweme_id="1", status=ManifestItemStatus.DOWNLOADED.value,
            child_task_id="t1", child_status="done",
        ),
        WorkflowManifestItem(item_id="2", aweme_id="2", status=ManifestItemStatus.SKIPPED.value),
    ])
    workflow_store.transition("w1", "dispatching")

    assert runner.refresh("w1") == "done"
    assert workflow_store.get_workflow("w1").status == "done"


def test_real_collection_failure_still_yields_partial_failed(tmp_path):
    runner, workflow_store, task_store = _runner(tmp_path)
    _add_done_child(task_store)
    workflow_store.bulk_upsert_manifest_items("w1", [
        WorkflowManifestItem(
            item_id="1", aweme_id="1", status=ManifestItemStatus.DOWNLOADED.value,
            child_task_id="t1", child_status="done",
        ),
        WorkflowManifestItem(item_id="2", aweme_id="2", status=ManifestItemStatus.FAILED.value),
    ])
    workflow_store.transition("w1", "dispatching")

    assert runner.refresh("w1") == "partial_failed"
    assert workflow_store.get_workflow("w1").status == "partial_failed"

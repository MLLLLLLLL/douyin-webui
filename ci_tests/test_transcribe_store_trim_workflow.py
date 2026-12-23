# coding: utf-8
"""T2：TranscribeTaskStore.trim() 不得裁剪采集转写工作流的子任务（文稿归工作流持有）。"""

from __future__ import annotations

import json
from pathlib import Path

from services.transcribe.models import TranscribeTask
from services.transcribe.store import TranscribeTaskStore


def _created_at(i: int) -> str:
    """字典序即时间序：i 越小越旧。"""
    return f"2026-09-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}+08:00"


def _payload(task_id: str, i: int, *, workflow: bool) -> dict:
    if workflow:
        source = {
            "type": "workflow_manifest",
            "workflow_id": "w_demo",
            "manifest_item_id": f"item_{i}",
            "display_name": f"wf_{i}.mp4",
        }
    else:
        source = {"type": "path", "display_name": f"a_{i}.mp4"}
    return {
        "task_id": task_id,
        "status": "done",
        "source": source,
        "created_at": _created_at(i),
        "updated_at": _created_at(i),
        "finished_at": _created_at(i),
    }


def _seed(root: Path, *, workflow_count: int, normal_count: int) -> tuple[list[str], list[str]]:
    """直接写 tasks.json 与任务目录（比逐个 create_task 快，且不会在播种途中触发裁剪）；
    工作流子任务放在最前面，即全库最旧——旧逻辑下它们一定是首批 victim。"""
    tasks: dict[str, dict] = {}
    workflow_ids: list[str] = []
    normal_ids: list[str] = []
    i = 0
    for _ in range(workflow_count):
        tid = f"t_wf_{i:03d}"
        tasks[tid] = _payload(tid, i, workflow=True)
        workflow_ids.append(tid)
        i += 1
    for _ in range(normal_count):
        tid = f"t_{i:03d}"
        tasks[tid] = _payload(tid, i, workflow=False)
        normal_ids.append(tid)
        i += 1
    (root / "tasks.json").write_text(json.dumps({"tasks": tasks}, ensure_ascii=False), encoding="utf-8")
    for tid in tasks:
        d = root / tid
        d.mkdir()
        (d / "transcript.md").write_text("# 文稿", encoding="utf-8")
    return workflow_ids, normal_ids


def test_trim_never_removes_workflow_tasks_or_their_directories(tmp_path):
    workflow_ids, normal_ids = _seed(tmp_path, workflow_count=4, normal_count=102)
    store = TranscribeTaskStore(root=tmp_path)

    removed = store.trim()

    # 普通终态任务 102 > 默认上限 100：只裁掉最旧的 2 个普通任务
    assert removed == 2
    for tid in normal_ids[:2]:
        assert store.get_task(tid) is None
        assert not (tmp_path / tid).exists()
    # 工作流子任务虽然是全库最旧的 4 条，仍全部保留，目录与文稿完好
    for tid in workflow_ids:
        assert store.get_task(tid) is not None
        assert (tmp_path / tid / "transcript.md").is_file()
    assert store.list_tasks(limit=1)["total"] == 104


def test_create_task_auto_trim_skips_workflow_tasks(tmp_path):
    workflow_ids, normal_ids = _seed(tmp_path, workflow_count=3, normal_count=100)
    store = TranscribeTaskStore(root=tmp_path)
    newest = TranscribeTask(
        task_id="t_newest",
        status="done",
        source={"type": "path", "display_name": "newest.mp4"},
        created_at=_created_at(10_000),
        updated_at=_created_at(10_000),
    )

    store.create_task(newest)  # 第 101 个普通终态任务 → create_task 末尾自动触发 trim()

    assert store.get_task(normal_ids[0]) is None  # 最旧的普通任务被裁
    assert store.get_task("t_newest") is not None
    for tid in workflow_ids:
        assert store.get_task(tid) is not None
        assert (tmp_path / tid).is_dir()


def test_trim_limit_is_read_at_call_time(tmp_path):
    _seed(tmp_path, workflow_count=0, normal_count=10)
    store = TranscribeTaskStore(root=tmp_path)
    store.MAX_KEPT_TASKS = 3  # 按实例覆盖上限（默认仍是类属性 100）

    assert store.trim() == 7
    assert store.list_tasks(limit=1)["total"] == 3

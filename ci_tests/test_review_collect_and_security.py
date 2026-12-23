"""Regression coverage for redirect protection and collection cancellation."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests

from services.api_profiles.adapters import AdapterError, discover_models


@pytest.mark.parametrize("location", ["http://127.0.0.1", "http://10.0.0.1", "http://169.254.169.254", "http://[::1]", "https://8.8.4.4"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_api_profile_redirect_ssrf(monkeypatch, location, status):
    response = requests.Response()
    response.status_code = status
    response.headers["Location"] = location
    get = Mock(return_value=response)
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(AdapterError) as error:
        discover_models({"base_url": "https://8.8.8.8/v1", "credentials": {"api_key": "test-secret"}})
    assert error.value.code == "redirect_not_allowed"
    assert "test-secret" not in str(error.value)
    assert get.call_count == 1
    assert get.call_args.kwargs["allow_redirects"] is False


def test_api_profile_direct_response(monkeypatch):
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"data": [{"id": "test-model"}]}'
    monkeypatch.setattr(requests, "get", Mock(return_value=response))
    assert discover_models({"base_url": "https://8.8.8.8/v1", "credentials": {"api_key": "test"}})[0].model_id == "test-model"


def test_upload_dependency_is_declared_and_route_imports(monkeypatch):
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    import web_server
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(dep.startswith("python-multipart==") for dep in project["project"]["dependencies"])
    assert any(dep.startswith("python-multipart==") for dep in (root / "requirements.txt").read_text(encoding="utf-8").splitlines())
    monkeypatch.setenv("DOUYIN_GET_FORCE_AUTH", "1")
    monkeypatch.setenv("DOUYIN_GET_ACCESS_KEY", "test-upload-route-token")
    from fastapi.testclient import TestClient
    response = TestClient(web_server.app).post("/api/transcribe/upload-draft", content=b"",
        headers={"Authorization": "Bearer test-upload-route-token"})
    assert response.status_code == 422
    assert any(error["loc"] == ["body", "file"] for error in response.json()["detail"])


@pytest.mark.parametrize("mode", ["single", "user", "search"])
def test_collect_cancel_preserves_partial_exports(monkeypatch, tmp_path, mode):
    import main
    finished, saved, history = [], [], []
    cancelled = False
    rows = [{"aweme_id": str(i), "work_id": str(i), "work_url": str(i), "author": {}} for i in (1, 2)]

    class API:
        def __init__(self, *_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def fetch_user_profile(self, *_):
            return {"user": {}}

        async def fetch_user_all_works(self, *_, **kwargs):
            return rows

        async def search_some_general_work(self, *_, **kwargs):
            return [{"aweme_info": row} for row in rows]

    def complete(row, *_):
        nonlocal cancelled
        finished.append(row["work_id"])
        cancelled = True

    monkeypatch.setattr(main, "DouyinAPI", API)
    monkeypatch.setattr(API, "fetch_user_profile", AsyncMock(return_value={"user": {"nickname": "test"}}))
    monkeypatch.setattr(main, "handle_work_info", lambda row: row)
    monkeypatch.setattr(main, "complete_work", complete)
    monkeypatch.setattr(main, "save_to_xlsx", lambda data, _: saved.extend(data))
    monkeypatch.setattr(main, "_finish_operation", lambda status, *args: history.append(status))
    spider = main.Data_Spider()
    monkeypatch.setattr(spider, "spider_work", lambda _, url: rows[int(url) - 1])
    kwargs = dict(base_path={"excel": str(tmp_path)}, save_choice="excel", export_unified=False, should_cancel=lambda: cancelled)
    auth = SimpleNamespace(cookie_str="")
    if mode == "single":
        result = spider.spider_some_work(auth, ["1", "2"], excel_name="test", **kwargs)
    elif mode == "user":
        result = spider.spider_user_all_work(auth, "https://www.douyin.com/user/test", **kwargs)
    else:
        result = spider.spider_some_search_work(auth, "test", 2, sort_type="0", publish_time="0", **kwargs)
    assert finished == ["1"]
    assert result == saved == [rows[0]]
    assert history == ["cancelled"]


@pytest.mark.parametrize("mode", ["user", "search"])
def test_cancel_stops_pagination(monkeypatch, mode):
    from services.collect.api import DouyinAPI
    api = object.__new__(DouyinAPI)
    cancelled = False

    async def page(*_, **__):
        nonlocal cancelled
        cancelled = True
        return {"aweme_list": [{"id": 1}], "data": [{"id": 1}], "has_more": 1, "max_cursor": 1}

    fetch = AsyncMock(side_effect=page)
    monkeypatch.setattr(api, "fetch_videos", fetch)
    monkeypatch.setattr(api, "search_general_work", fetch)
    if mode == "user":
        result = asyncio.run(api.fetch_user_all_works("u", should_cancel=lambda: cancelled))
    else:
        result = asyncio.run(api.search_some_general_work("q", 100, should_cancel=lambda: cancelled))
    assert len(result) == 1
    assert fetch.call_count == 1


@pytest.mark.parametrize("mode", ["single", "user", "search"])
def test_collect_cancel_api_status(monkeypatch, tmp_path, mode):
    import main
    from api import data as data_api
    from services.collect import progress_registry
    from services.collect.bridge import CurrentBridge
    monkeypatch.setattr(progress_registry, "COLLECTION_PROGRESS", {})
    monkeypatch.setattr(data_api, "util_init", lambda: (SimpleNamespace(cookie_str=""), {}))
    monkeypatch.setattr(data_api, "resolve_output_dir", lambda *_: str(tmp_path))
    monkeypatch.setattr(CurrentBridge, "resolve_short_url", lambda url: url)
    monkeypatch.setattr(CurrentBridge, "normalize_user_url", lambda url: url)

    def collect(*_, should_cancel, **__):
        cid = next(iter(progress_registry.COLLECTION_PROGRESS))
        asyncio.run(data_api.api_progress_cancel(cid, True))
        assert should_cancel()
        return [{"work_id": "1"}]

    monkeypatch.setattr(main.Data_Spider, "spider_some_work", collect)
    monkeypatch.setattr(main.Data_Spider, "spider_user_all_work", collect)
    monkeypatch.setattr(main.Data_Spider, "spider_some_search_work", collect)
    req, route = {
        "single": (data_api.SingleWorkRequest(work_url="https://www.douyin.com/video/1"), data_api.api_fetch_single),
        "user": (data_api.UserWorksRequest(user_url="https://www.douyin.com/user/u"), data_api.api_fetch_user),
        "search": (data_api.SearchWorksRequest(query="test", require_num=2), data_api.api_fetch_search),
    }[mode]
    result = asyncio.run(route(req, True))
    entry = next(iter(progress_registry.COLLECTION_PROGRESS.values()))
    assert result["data"]["status"] == entry["status"] == "cancelled"
    assert entry["_elapsed_frozen"]


@pytest.mark.parametrize("target_type", ["user", "work"])
def test_deep_collect_failure_summary(monkeypatch, target_type):
    from services.collect import orchestrator as mod
    target = {"target_type": target_type, "sec_uid": "u", "aweme_id": "1"}
    monkeypatch.setattr(mod.CurrentBridge, "normalize_target", lambda _: target)
    monkeypatch.setattr(mod.CurrentBridge, "resolve_target", AsyncMock(return_value=target))
    monkeypatch.setattr(mod, "_video_ids_for", lambda _: ["1"])
    for name in ("ProfileService", "VideoService", "CommentService", "ReplyService"):
        service = SimpleNamespace(run=AsyncMock(return_value={"total": 1, "failed": 1}),
                                  fetch=AsyncMock(return_value=[]), close=AsyncMock())
        monkeypatch.setattr(mod, name, Mock(return_value=service))
    stats = asyncio.run(mod.run_deep_collection("", ["target"], mod.DeepCollectOptions(crawl_comments=True, crawl_replies=True)))
    assert stats["failed"] == (4 if target_type == "user" else 2)
    assert stats["comments"] == stats["replies"] == 1


@pytest.mark.parametrize("count,failed,status", [(1, 1, "partial_failed"), (0, 1, "error"), (1, 0, "completed")])
def test_deep_collection_terminal_status(monkeypatch, tmp_path, count, failed, status):
    from api import data as data_api
    from services.collect import orchestrator, progress_registry
    monkeypatch.setattr(progress_registry, "COLLECTION_PROGRESS", {})
    monkeypatch.setattr(data_api, "util_init", lambda: (SimpleNamespace(cookie_str=""), {}))
    monkeypatch.setattr(data_api, "resolve_output_dir", lambda *_: str(tmp_path))
    history = Mock()
    monkeypatch.setattr(data_api, "_log_deep_operation", history)
    monkeypatch.setattr(orchestrator, "run_deep_collection", AsyncMock(return_value={"targets": 1, "comments": count, "failed": failed}))
    progress_registry.register("deep", "deep", "test")
    asyncio.run(data_api._run_deep_collection_task("deep", data_api.DeepCollectRequest(targets=["test"])))
    assert progress_registry.COLLECTION_PROGRESS["deep"]["status"] == status
    assert history.call_args.kwargs["status"] == ("failed" if failed else "success")

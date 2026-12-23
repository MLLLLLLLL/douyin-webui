# coding=utf-8
"""T3：接口业务错误（HTTP 200 + status_code != 0）必须显式失败；单条作品失败不丢整批。"""
from __future__ import annotations

import asyncio
from unittest import mock

import pytest

import main
from services.collect.api import CollectApiError, DouyinAPI
from utils.collect_session import CollectSessionConfig, create_session

LOGIN_FAILED = {"status_code": 8, "status_msg": "need login"}


# ---------- 假 HTTP 客户端 ----------

class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    async def get(self, url, params=None, headers=None):
        self.calls += 1
        return _FakeResponse(self.payload)


def _api_with_payload(monkeypatch, payload):
    # 不加载签名 JS（避免依赖 Node 运行时），不做真实签名，不建真实 httpx 客户端
    monkeypatch.setattr(DouyinAPI, "_load_sign_js", lambda self: None)
    api = DouyinAPI("")
    client = _FakeClient(payload)

    async def fake_get_client():
        return client

    async def fake_prepare(params, headers):
        return params, {"User-Agent": "ua"}

    monkeypatch.setattr(api, "_get_client", fake_get_client)
    monkeypatch.setattr(api, "_prepare_params", fake_prepare)
    return api, client


# ---------- (a) api.py ----------

def test_request_marks_non_zero_status_code_as_error(monkeypatch):
    api, _ = _api_with_payload(monkeypatch, LOGIN_FAILED)

    data = asyncio.run(api._request("https://www.douyin.com/aweme/v1/web/aweme/post/", {}, {}))

    assert data["status_code"] == 8
    assert data["status_msg"] == "need login"
    assert "need login" in data["error"]
    assert "Cookie" in data["error"]
    assert "need login" in api.last_error


def test_request_returns_payload_when_status_code_zero(monkeypatch):
    payload = {"status_code": 0, "aweme_list": [{"aweme_id": "1"}], "has_more": 0}
    api, _ = _api_with_payload(monkeypatch, payload)

    assert asyncio.run(api._request("https://x.example", {}, {})) == payload
    assert api.last_error == ""


def test_fetch_user_all_works_raises_collect_api_error(monkeypatch):
    api, client = _api_with_payload(monkeypatch, LOGIN_FAILED)

    with pytest.raises(CollectApiError, match="need login") as info:
        asyncio.run(api.fetch_user_all_works("MS4wLjABAAAAtest"))

    assert info.value.status_code == 8
    assert info.value.status_msg == "need login"
    assert isinstance(info.value, RuntimeError)
    assert client.calls == 1


def test_search_some_general_work_raises_collect_api_error(monkeypatch):
    api, _ = _api_with_payload(monkeypatch, LOGIN_FAILED)

    with pytest.raises(CollectApiError, match="need login"):
        asyncio.run(api.search_some_general_work("关键词", 10))


# ---------- (b) main.py 单条隔离 ----------

FAKE_USER_INFO = {"status_code": 0, "user": {"sec_uid": "sec", "nickname": "nick"}}


def _work(aweme_id: str) -> dict:
    return {"aweme_id": aweme_id, "author": {"sec_uid": "sec", "nickname": "nick"}, "desc": f"desc-{aweme_id}"}


class _FakeAsyncAPI:
    def __init__(self, cookie=""):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetch_user_profile(self, sec_user_id):
        return FAKE_USER_INFO

    async def fetch_user_all_works(self, sec_user_id):
        return [_work("1"), _work("2"), _work("3")]

    async def search_some_general_work(self, *args, **kwargs):
        return [{"aweme_info": _work("1")}, {"aweme_info": _work("2")}, {"aweme_info": _work("3")}]


def _flaky_handle_work_info(item):
    if item["aweme_id"] == "2":
        raise KeyError("video")
    return {
        "work_id": item["aweme_id"],
        "work_url": f"https://www.douyin.com/video/{item['aweme_id']}",
        "title": item["desc"],
    }


def _session(tmp_path, mode: str, target: str):
    return create_session(str(tmp_path), CollectSessionConfig(mode=mode, target=target), f"s-{mode}")


def _patched_main(session, completed):
    def fake_complete(work_info, *args, **kwargs):
        completed.append(work_info["work_id"])
        session.mark_completed(work_info["work_id"], work_info)

    return (
        mock.patch.object(main, "DouyinAPI", _FakeAsyncAPI),
        mock.patch.object(main, "handle_work_info", side_effect=_flaky_handle_work_info),
        mock.patch.object(main, "complete_work", side_effect=fake_complete),
        mock.patch.object(main, "export_profile_from_current_user", return_value={"csv": 0, "db": 0}),
    )


def test_user_loop_isolates_single_item_failure(tmp_path):
    session = _session(tmp_path, "user", "https://www.douyin.com/user/sec")
    completed = []
    p1, p2, p3, p4 = _patched_main(session, completed)
    with p1, p2, p3, p4:
        rows = main.Data_Spider().spider_user_all_work(
            auth=mock.Mock(cookie_str="cookie"),
            user_url="https://www.douyin.com/user/sec",
            base_path={"media": str(tmp_path), "excel": str(tmp_path)},
            save_choice="none",
            export_unified=False,
            session=session,
        )

    assert completed == ["1", "3"]
    assert session.completed_ids == {"1", "3"}
    assert session.failed_ids == {"2"}
    assert [row["work_id"] for row in rows] == ["1", "3"]


def test_search_loop_isolates_single_item_failure(tmp_path):
    session = _session(tmp_path, "search", "关键词")
    completed = []
    p1, p2, p3, p4 = _patched_main(session, completed)
    with p1, p2, p3, p4:
        rows = main.Data_Spider().spider_some_search_work(
            auth=mock.Mock(cookie_str="cookie"),
            query="关键词",
            require_num=3,
            base_path={"media": str(tmp_path), "excel": str(tmp_path)},
            save_choice="none",
            sort_type="0",
            publish_time="0",
            export_unified=False,
            session=session,
        )

    assert completed == ["1", "3"]
    assert session.failed_ids == {"2"}
    assert [row["work_id"] for row in rows] == ["1", "3"]


class _ProfileFailedAPI(_FakeAsyncAPI):
    async def fetch_user_profile(self, sec_user_id):
        return {"error": "接口返回错误 [8]: need login（Cookie 可能已失效或触发风控）", **LOGIN_FAILED}


def test_user_flow_turns_profile_error_dict_into_collect_api_error(tmp_path):
    with mock.patch.object(main, "DouyinAPI", _ProfileFailedAPI), \
            mock.patch.object(main, "export_profile_from_current_user", return_value={}):
        with pytest.raises(CollectApiError, match="need login"):
            main.Data_Spider().spider_user_all_work(
                auth=mock.Mock(cookie_str="cookie"),
                user_url="https://www.douyin.com/user/sec",
                base_path={"media": str(tmp_path), "excel": str(tmp_path)},
                save_choice="none",
                export_unified=False,
            )


# ---------- (c) video_service / orchestrator ----------

def test_video_service_raises_collect_api_error_when_retries_exhausted(tmp_path):
    from services.collect.services.video_service import VideoService

    with mock.patch.object(VideoService, "init_downloader", lambda self: None), \
            mock.patch(
                "services.collect.services.base_service.StorageManager",
                return_value=mock.MagicMock(data_dir=str(tmp_path)),
            ), \
            mock.patch("services.collect.services.base_service.CollectConfig"), \
            mock.patch("services.collect.services.base_service.DouyinAPI"):
        svc = VideoService("test_sec_uid", "cookie")
    svc.user_manager.get_crawler_config.return_value = {"max_retries": 2}

    async def login_failed(*args, **kwargs):
        return {"error": "接口返回错误 [8]: need login（Cookie 可能已失效或触发风控）", **LOGIN_FAILED}

    svc.api.fetch_videos = login_failed

    with pytest.raises(CollectApiError, match="need login") as info:
        asyncio.run(svc.fetch(delay=0))

    assert info.value.status_code == 8


def test_orchestrator_reports_collect_api_error_and_continues():
    from services.collect.orchestrator import CurrentBridge, DeepCollectOptions, run_deep_collection

    class _FakeService:
        def __init__(self, *args, **kwargs):
            pass

        async def close(self):
            pass

    class _LoginFailedVideo(_FakeService):
        async def run(self, **kwargs):
            raise CollectApiError(
                "作品接口连续失败 2 次，最后错误: 接口返回错误 [8]: need login（Cookie 可能已失效或触发风控）",
                status_code=8, status_msg="need login",
            )

    messages = []
    with mock.patch.object(CurrentBridge, "normalize_target", return_value={
            "target_type": "user", "source_target": "https://www.douyin.com/user/sec123", "sec_uid": "sec123",
    }), mock.patch("services.collect.orchestrator.VideoService", _LoginFailedVideo):
        stats = asyncio.run(run_deep_collection(
            "cookie", ["https://www.douyin.com/user/sec123"],
            DeepCollectOptions(crawl_profile=False, crawl_posts=True),
            on_progress=messages.append,
        ))

    assert stats["failed"] == 1
    assert stats["targets"] == 0
    assert any("接口返回错误，已跳过该用户" in m and "need login" in m for m in messages)

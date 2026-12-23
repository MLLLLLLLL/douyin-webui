# coding=utf-8
"""ci_tests/ 共享 fixtures（CI 回归测试）。

模块级代码必须先于任何项目模块导入执行：
1. DOUYIN_GET_HOST / DOUYIN_GET_ALLOWED_HOSTS 默认值（TestClient 默认 Host 为 testserver）；
2. DOUYIN_GET_RUNTIME_ROOT → session 级临时目录，所有 get_runtime_root() 派生路径
   （datas/、logs/、datas/secrets、datas/config/api_profiles.json 等）都不再触碰真实 datas/。
3. DOUYIN_GET_DISABLE_HISTORY_AUDIT=1：转写任务进入终态会写历史审计库，
   ci_tests 内推进到 done/failed 的用例须自设此开关。
autouse fixture：
4. 每个用例注入独立的 API Profile 服务单例，并清空开发机 shell 中可能残留的真实凭证环境变量。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("DOUYIN_GET_HOST", "127.0.0.1")
os.environ.setdefault("DOUYIN_GET_ALLOWED_HOSTS", "testserver")
# 转写任务进入终态会写历史审计库（datas/sqlite/douyin.db，见
# services/transcribe/store.py::_log_transcribe_terminal_operation）。ci_tests 内所有把任务
# 推进到 done/failed 的用例（runner 重跑、云端上限等）依赖此开关避免污染真实历史库。
os.environ.setdefault("DOUYIN_GET_DISABLE_HISTORY_AUDIT", "1")

_RUNTIME_ROOT_ENV = "DOUYIN_GET_RUNTIME_ROOT"
_RUNTIME_ROOT_PREFIX = "douyin-get-test-"
_REAL_CREDENTIAL_ENV_KEYS = (
    "DOUYIN_LLM_BASE_URL", "DOUYIN_LLM_API_KEY", "DOUYIN_LLM_MODEL",
    "ASR_QWEN_API_KEY",
    "ASR_IFLYTEK_APP_ID", "ASR_IFLYTEK_API_KEY", "ASR_IFLYTEK_API_SECRET",
)


def _ensure_isolated_runtime_root() -> tuple[Path, bool]:
    """返回 (临时运行时根目录, 是否由本文件创建)。

    cookie/get_douyin_cookie.py、dy_live/server.py、utils/download_settings.py、app_entry.py
    会在 import 时用 get_runtime_root() 求值模块级常量，因此必须在导入它们之前设置环境变量。
    开发者 shell 中若已有指向真实部署的 DOUYIN_GET_RUNTIME_ROOT，同样被覆盖，防止测试写入真实数据。
    """
    current = os.environ.get(_RUNTIME_ROOT_ENV, "").strip()
    if current:
        candidate = Path(current)
        if candidate.name.startswith(_RUNTIME_ROOT_PREFIX) and candidate.is_dir():
            return candidate, False  # 同一 session 内另一个 conftest 已创建
    created = Path(tempfile.mkdtemp(prefix=_RUNTIME_ROOT_PREFIX))
    os.environ[_RUNTIME_ROOT_ENV] = str(created)
    return created, True


_TEST_RUNTIME_ROOT, _OWNS_TEST_RUNTIME_ROOT = _ensure_isolated_runtime_root()


def pytest_sessionfinish(session, exitstatus):
    """session 结束删除临时运行时目录（先尽力关闭 sqlite 连接，Windows 下否则无法删除）。"""
    if not _OWNS_TEST_RUNTIME_ROOT:
        return
    history_db = sys.modules.get("services.history_db")
    if history_db is not None:
        try:
            history_db.shutdown_connections()
        except Exception:
            pass
    shutil.rmtree(_TEST_RUNTIME_ROOT, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_api_profile_service(tmp_path, monkeypatch):
    """每个用例使用独立的 API Profile 存储与服务单例，并屏蔽开发机真实凭证环境变量。"""
    for name in _REAL_CREDENTIAL_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    from services.api_profiles import service as api_profile_service_module
    from services.api_profiles.store import ApiProfileStore

    isolated = api_profile_service_module.ApiProfileService(
        ApiProfileStore(tmp_path / "api_profile_runtime")
    )
    monkeypatch.setattr(api_profile_service_module, "_SERVICE", isolated)


@pytest.fixture
def isolated_collect_env(tmp_path, monkeypatch):
    """把采集模块的运行时根目录、SQLite 库与历史库全部隔离到 tmp_path。

    - storage.py / database.py / history_db.py 各自持有 get_runtime_root 引用，需分别 patch；
    - CSV 根目录与用户目录名固定，避免 ContextVar 状态干扰；
    - 结束时关闭并移除本用例创建的 SQLiteDatabase / HistoryDatabase 单例，
      否则 Windows 下临时目录会因文件句柄占用而无法删除，且单例会串到其他用例。
    """
    from services.collect.field_config import CollectConfig

    monkeypatch.setattr("services.collect.services.storage.get_runtime_root", lambda: tmp_path)
    monkeypatch.setattr("services.collect.database.get_runtime_root", lambda: tmp_path)
    monkeypatch.setattr("services.history_db.get_runtime_root", lambda: tmp_path)
    monkeypatch.setattr(CollectConfig, "get_runtime_csv_root", lambda self: None)
    monkeypatch.setattr(CollectConfig, "get_runtime_csv_dir_name", lambda self, sec_uid: "test_user")

    yield tmp_path

    from services.collect.database import SQLiteDatabase
    from services.history_db import HistoryDatabase

    root = tmp_path.resolve()

    def _under_tmp(key: object) -> bool:
        # 单例键为 db_path 字符串；database.get_database 会对路径 .resolve()，
        # 与 tmp_path 原文可能大小写/短路径不同，统一 resolve 后再比较
        try:
            return Path(str(key)).resolve().is_relative_to(root)
        except (OSError, ValueError):
            return False

    for key, instance in list(SQLiteDatabase._instances.items()):
        if _under_tmp(key):
            try:
                instance.close()
            except Exception:
                pass
            SQLiteDatabase._instances.pop(key, None)
    for key, instance in list(HistoryDatabase._instances.items()):
        if _under_tmp(key):
            instance.close_thread_conn()
            HistoryDatabase._instances.pop(key, None)

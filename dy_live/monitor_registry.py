# coding=utf-8
"""直播监控的进程内状态。

所有 monitor 生命周期状态都由本模块持有。``server.py`` 与路由层通过
``registry.xxx`` 访问，测试也在这里隔离——这样 monkeypatch 的替换才会作用到
真正的读取方，而不是只改了某个模块的局部别名。

状态分组：

- ``monitors``：活跃监控运行时信息（live_obj / thread / log_path / ...）
- ``draining``：正在收尾下播的监控
- ``finalizing_jobs``：正在执行 finalize 的任务
- ``start_reservations``：启动配额预留
- ``completed_transcript_files``：已完成转写的文件索引
- ``pending_audio_cleanup``：待清理的云端音频
- ``finalized_states``：已停止监控的最终状态（容量受限，随状态文件持久化）

``lock`` 保护以上全部字典；``save_lock`` 单独串行化状态文件的 tmp 写 + replace。
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

from utils.app_paths import get_runtime_root

_SAFE_MONITOR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def is_safe_monitor_id(value: object) -> bool:
    """monitor_id 会被拼进 glob/文件路径；只允许字母/数字/点/下划线/连字符。"""
    return isinstance(value, str) and bool(_SAFE_MONITOR_ID_RE.fullmatch(value)) and value not in {".", ".."}

monitors: dict[str, dict] = {}
draining: dict[str, dict] = {}
finalizing_jobs: dict[str, dict] = {}
start_reservations: dict[str, object] = {}
completed_transcript_files: dict[str, list[str]] = {}
pending_audio_cleanup: dict[str, dict] = {}
finalized_states: dict[str, dict] = {}
FINALIZED_STATES_MAX = 100

lock = threading.Lock()
save_lock = threading.Lock()

# 并发监听配额：同一进程最多同时运行 N 个直播监听（每个独占线程/WS/录音/ASR 资源）。
# 可用环境变量 DOUYIN_LIVE_MAX_MONITORS 覆盖（便于部署与测试）。
MAX_ACTIVE_MONITORS = int(os.environ.get("DOUYIN_LIVE_MAX_MONITORS", "5"))
# 状态文件连续写失败达到该次数后标记「写失败」，供 list API 与日志告警。
MONITORS_SAVE_FAILURE_THRESHOLD = 3

# —— 持久化路径 ——
# 与状态同处一地：测试替换这里即可把整组监控状态隔离到临时目录，
# 不必再分别 patch server 上的多个常量。
_datas_root = get_runtime_root() / "datas"
state_path: Path = _datas_root / "monitor_states.json"
logs_dir: Path = _datas_root / "live_logs"

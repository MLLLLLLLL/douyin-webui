# coding: utf-8
"""常驻 Node 签名进程。

PyExecJS 的 ``call`` 每次都会新起一个 Node 进程并重新执行整份 douyin.js
（本机实测约 60ms/次）；这里用一个长期存活的 Node 子进程承载同一份 JS，
通过 stdin/stdout 的 JSON 行协议调用，单次签名降到亚毫秒级。
"""

from __future__ import annotations

import atexit
import json
import shutil
import subprocess
import threading
from pathlib import Path


class SignerError(RuntimeError):
    """签名进程不可用或协议失配。"""


class PersistentSigner:
    def __init__(self, script_path: str | Path, *, node: str | None = None):
        self._script_path = str(script_path)
        self._node = node or shutil.which("node") or ""
        if not self._node:
            raise SignerError("未找到 Node.js，无法启动常驻签名进程")
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._next_id = 0

    def _start_locked(self) -> None:
        server = Path(__file__).with_name("signer_server.js")
        self._proc = subprocess.Popen(
            [self._node, str(server), self._script_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

    def _stop_locked(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _call_once_locked(self, method: str, query: str, user_agent: str) -> str:
        if self._proc is None or self._proc.poll() is not None:
            self._start_locked()
        proc = self._proc
        assert proc is not None
        self._next_id += 1
        request_id = self._next_id
        payload = json.dumps(
            {"id": request_id, "method": method, "query": query, "ua": user_agent},
            ensure_ascii=False,
        )
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
        except (BrokenPipeError, OSError, AttributeError) as exc:
            raise SignerError(f"签名进程通信失败: {exc}") from exc
        if not line:
            detail = ""
            try:
                detail = (proc.stderr.read() or "")[:500]
            except Exception:
                pass
            raise SignerError(f"签名进程已退出: {detail}".strip())
        try:
            response = json.loads(line)
        except ValueError as exc:
            raise SignerError(f"签名进程返回非法 JSON: {line[:200]}") from exc
        if response.get("id") != request_id:
            raise SignerError("签名进程响应序号不匹配")
        if response.get("error"):
            raise SignerError(str(response["error"])[:1000])
        result = response.get("result")
        if not isinstance(result, str):
            raise SignerError("签名进程返回了非字符串结果")
        return result

    def call(self, method: str, query: str, user_agent: str) -> str:
        with self._lock:
            for attempt in range(2):
                try:
                    return self._call_once_locked(method, query, user_agent)
                except SignerError:
                    self._stop_locked()
                    if attempt:
                        raise
        raise SignerError("签名进程不可用")

    def close(self) -> None:
        with self._lock:
            self._stop_locked()


_SHARED: dict[tuple[str, object], PersistentSigner] = {}
_SHARED_LOCK = threading.Lock()


def get_shared_signer(script_path: str | Path, version: object = None) -> PersistentSigner:
    resolved = str(Path(script_path).resolve())
    key = (resolved, version)
    with _SHARED_LOCK:
        signer = _SHARED.get(key)
        if signer is None:
            signer = PersistentSigner(resolved)
            _SHARED[key] = signer
            atexit.register(signer.close)
        return signer


def close_shared_signers(script_path: str | Path) -> None:
    """关闭某个脚本的全部常驻签名进程（脚本内容变化时调用）。"""
    resolved = str(Path(script_path).resolve())
    with _SHARED_LOCK:
        keys = [key for key in _SHARED if key[0] == resolved]
        signers = [_SHARED.pop(key) for key in keys]
    for signer in signers:
        signer.close()

# coding=utf-8
"""应用级运行时单例。

lifespan 启动、路由处理与后台 worker 共用同一组实例。所有访问都必须经过
``ensure_*`` 函数，不要在别处缓存实例或另建单例。

采用延迟 import，避免模块加载期触碰 services.transcribe（此时尚未初始化）。
"""

from __future__ import annotations

import threading

_transcribe_store = None
_transcribe_worker = None
_transcribe_worker_lock = threading.Lock()
_transcribe_store_lock = threading.Lock()
_workflow_store = None
_workflow_worker = None
_workflow_worker_lock = threading.Lock()
_workflow_store_lock = threading.Lock()


def ensure_transcribe_store():
    """获取（或懒加载）转写任务 Store 单例（双重检查锁，防并发重复实例化）。"""
    global _transcribe_store
    if _transcribe_store is None:
        with _transcribe_store_lock:
            if _transcribe_store is None:
                from services.transcribe.store import TranscribeTaskStore

                _transcribe_store = TranscribeTaskStore()
                _transcribe_store.load()
    return _transcribe_store


def ensure_transcribe_worker():
    """获取（或懒加载并启动）转写单 worker 队列。"""
    global _transcribe_worker
    if _transcribe_worker is None:
        with _transcribe_worker_lock:
            if _transcribe_worker is None:
                from services.transcribe.queue_worker import TranscribeQueueWorker

                _transcribe_worker = TranscribeQueueWorker(ensure_transcribe_store())
                _transcribe_worker.start()
    return _transcribe_worker


def ensure_workflow_store():
    """获取采集转写工作流持久化 Store 单例。"""
    global _workflow_store
    if _workflow_store is None:
        with _workflow_store_lock:
            if _workflow_store is None:
                from services.transcribe.workflow_store import WorkflowStore
                _workflow_store = WorkflowStore()
    return _workflow_store


def ensure_workflow_worker():
    """启动与单媒体转写 worker 隔离的工作流 worker。"""
    global _workflow_worker
    if _workflow_worker is None:
        with _workflow_worker_lock:
            if _workflow_worker is None:
                from services.transcribe.collection_adapter import DataSpiderCollectionAdapter
                from services.transcribe.workflow_worker import WorkflowWorker
                _workflow_worker = WorkflowWorker(
                    ensure_workflow_store(),
                    ensure_transcribe_store(),
                    ensure_transcribe_worker(),
                    DataSpiderCollectionAdapter(),
                )
                _workflow_worker.start()
    return _workflow_worker

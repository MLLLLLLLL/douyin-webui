# coding=utf-8
"""运行根目录门面：`douyin_get.core.paths` 的转发层。

存在理由不是薄薄一层转发，而是**导入即生效的路径注入**：``utils`` 层本身位于
项目根而不是 ``src/``，任何 ``from douyin_get...`` 都要求 ``src/`` 已在
``sys.path`` 上。本模块在被导入时完成这件事，于是 24 个后续调用方不必各自
判断自己是否经由了一个做过 bootstrap 的入口。

同时它是替换运行根目录的**接缝**：需要在测试里改变运行根的调用点（如
``download_settings``）一律写成 ``app_paths.get_runtime_root()``（模块属性访问），
于是 ``monkeypatch.setattr(app_paths, "get_runtime_root", ...)`` 对它们生效。
只在导入处读一次、不参与测试隔离的调用方仍可用
``from utils.app_paths import get_runtime_root``；但某个模块一旦需要被隔离，
就必须改成模块属性访问——局部绑定会让 patch 静默失效，且不会有任何报错。

本模块刻意不承载任何业务逻辑；新增内容请放到 ``douyin_get.core.paths``。
"""

from __future__ import annotations

from bootstrap import ensure_src_path

ensure_src_path()

from douyin_get.core.paths import get_bundle_root, get_runtime_root

__all__ = ["get_bundle_root", "get_runtime_root"]

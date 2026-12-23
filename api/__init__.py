# coding=utf-8
"""FastAPI 路由分包。

每个模块导出一个 ``router``（无 prefix），由 ``web_server.api_router`` 统一挂载到
``/api`` 并继承鉴权依赖。模块之间不得互相 import 路由，共享逻辑放进 ``common``。
"""

# coding: utf-8
"""直播 WebSocket 握手参数容器。"""

from __future__ import annotations


class Params:
    def __init__(self):
        self.params: dict = {}

    def add_param(self, key, value):
        self.params[key] = value
        return self

    def get(self):
        return self.params

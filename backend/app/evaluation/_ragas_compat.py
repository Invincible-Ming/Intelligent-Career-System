"""ragas 0.3.9 与 langchain-community 0.4.x 的导入期垫片。

ragas 的 `llms/base.py` 硬编码导入了 `langchain_community.chat_models.vertexai`，
该模块在 langchain-community 0.4 中已被移除；而主项目依赖 langchain-core 1.x，
无法把 langchain-community 降级到 0.3。

本项目从不使用 Vertex AI，这里只补一个占位模块让 ragas 能完成导入。
上游修复后可删除本文件与 adapter 中的 install() 调用。
"""
from __future__ import annotations

import sys
import types

_MODULE = "langchain_community.chat_models.vertexai"


class _UnavailableChatVertexAI:
    """占位类：真正调用时立即失败，避免被误用为可用后端。"""

    def __init__(self, *args, **kwargs):
        raise RuntimeError("本项目未启用 Vertex AI，ragas 仅需要该符号完成导入")


def install() -> None:
    if _MODULE in sys.modules:
        return
    try:
        __import__(_MODULE)
        return
    except ModuleNotFoundError:
        pass
    shim = types.ModuleType(_MODULE)
    shim.ChatVertexAI = _UnavailableChatVertexAI
    sys.modules[_MODULE] = shim

"""调用预算只统计一次模型请求，积分结算有独立截止时间（F03 / F04）。"""
import asyncio
import time
import uuid

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from app.agents.workflow import chat_agent_config
from app.core.config import settings
from app.core.limits import InvocationBudget, ModelBudgetCallback, invocation_budget
from app.services.credits import ModelCharge


def budget(calls: int = 5) -> InvocationBudget:
    return InvocationBudget(deadline=time.monotonic() + 30, max_calls=calls)


def fake_model() -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=iter([AIMessage(content="好的")]),
                                callbacks=[ModelBudgetCallback()])


@pytest.mark.anyio
async def test_one_model_request_charges_the_budget_once():
    model = fake_model()
    tracker = budget()
    token = invocation_budget.set(tracker)
    try:
        await model.ainvoke("你好")
    finally:
        invocation_budget.reset(token)
    assert tracker.calls == 1


@pytest.mark.anyio
async def test_duplicate_callback_on_config_would_count_twice():
    """回归说明：为什么不许在 agent config 里再挂一份回调。"""
    model = fake_model()
    tracker = budget()
    token = invocation_budget.set(tracker)
    try:
        await model.ainvoke("你好", config={"callbacks": [ModelBudgetCallback()]})
    finally:
        invocation_budget.reset(token)
    assert tracker.calls == 2


def test_agent_config_only_carries_recursion_limit():
    config = chat_agent_config()
    assert config == {"recursion_limit": 24}
    assert "callbacks" not in chat_agent_config(recursion_limit=10)


@pytest.mark.anyio
async def test_settlement_timeout_is_bounded(monkeypatch):
    charge = ModelCharge(entry_id=uuid.uuid4(), owner_id=uuid.uuid4())

    async def hang():
        await asyncio.sleep(30)

    monkeypatch.setattr(charge, "settle", hang)
    monkeypatch.setattr(settings, "CREDIT_SETTLE_TIMEOUT", 0.2)
    started = time.monotonic()
    await charge.finish()
    assert time.monotonic() - started < 2       # 超时后立即返回，不无限等待
    assert charge.completed is False            # 失败没有被当成成功扣费


@pytest.mark.anyio
async def test_settlement_finishes_after_caller_cancelled(monkeypatch):
    charge = ModelCharge(entry_id=uuid.uuid4(), owner_id=uuid.uuid4())
    settled = asyncio.Event()

    async def slow_settle():
        await asyncio.sleep(0.1)
        settled.set()

    monkeypatch.setattr(charge, "settle", slow_settle)
    monkeypatch.setattr(settings, "CREDIT_SETTLE_TIMEOUT", 5)
    task = asyncio.create_task(charge.finish())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert settled.is_set()                    # 取消后仍然完成结算，但耗时有上限

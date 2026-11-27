"""Bounded task memory for worker model inputs; never a replacement for exact checkpoints."""
import json
from contextvars import ContextVar

task_memory_context: ContextVar[dict | None] = ContextVar("task_memory_context", default=None)


def attach_task_memory(user_prompt):
    memory = task_memory_context.get()
    if memory is None:
        return user_prompt
    # Decisions/constraints are data. They cannot change tool permissions, owners,
    # budgets or system rules. Keep exact inputs/results in checkpoint storage.
    bounded = {"task_brief": memory.get("task_brief", {}), "brief_version": memory.get("brief_version", 1), "goal": str(memory.get("goal", ""))[:300],
        "constraints": memory.get("constraints", {}),
        "completed_steps": memory.get("completed_steps", [])[-10:],
        "next_step": str(memory.get("next_step", ""))[:200],
        "decisions": [{"feedback": str(d.get("feedback", ""))[:500]} for d in memory.get("decisions", [])[-2:]],
        "open_questions": [str(q)[:200] for q in memory.get("open_questions", [])[-3:]]}
    try:
        data = json.loads(user_prompt)
    except ValueError:
        data = user_prompt
    return json.dumps({"task_memory": bounded, "current_task_data": data}, ensure_ascii=False, separators=(",", ":"))

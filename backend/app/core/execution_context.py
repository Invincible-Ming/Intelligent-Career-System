"""Server-owned causal identity; user text can never select another owner's trace."""
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ExecutionContext:
    owner_id: UUID
    execution_id: str
    span_id: UUID | None = None


execution_context: ContextVar[ExecutionContext | None] = ContextVar('execution_context', default=None)

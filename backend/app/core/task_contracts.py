"""User-confirmed task data. Goals never grant tools, roles or extra budget."""
from pydantic import BaseModel, ConfigDict, Field, field_validator


class TaskBrief(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    goal: str = Field(min_length=1, max_length=500)
    constraints: list[str] = Field(default_factory=list, max_length=12)
    success_criteria: list[str] = Field(default_factory=list, max_length=12)

    @field_validator('constraints', 'success_criteria')
    @classmethod
    def bounded_items(cls, values):
        if any(not value.strip() or len(value) > 250 for value in values):
            raise ValueError('每条目标约束须为 1—250 字')
        return list(dict.fromkeys(value.strip() for value in values))

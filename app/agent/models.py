from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    goal: str = Field(min_length=1, max_length=4000)
    page_id: str | None = Field(default=None, alias="pageId")


class AgentStep(BaseModel):
    index: int
    tool: str
    status: str
    detail: str | None = None
    latency_ms: int = 0


class AgentRun(BaseModel):
    id: str
    goal: str
    page_id: str | None = None
    status: str
    steps: list[AgentStep] = Field(default_factory=list)
    result: dict[str, Any] | None = None
    answer: str | None = None
    approval_required: bool = False
    saved_page_id: str | None = None
    published: bool = False
    error: str | None = None

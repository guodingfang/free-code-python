from pydantic import BaseModel, ConfigDict, Field


class AgentApproveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    page_id: str | None = Field(default=None, alias="pageId")

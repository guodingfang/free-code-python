from pydantic import BaseModel, Field


class AgentPublishRequest(BaseModel):
    env: str = Field(default="prod", pattern="^(test|pre|prod)$")

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# auto 由模型判断；create/modify 是调用方明确表态，优先于模型。
AgentMode = Literal["auto", "create", "modify"]


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    goal: str = Field(min_length=1, max_length=4000)
    page_id: str | None = Field(default=None, alias="pageId")
    page_schema: dict[str, Any] | None = Field(default=None, alias="pageSchema")
    base_version: int | None = Field(default=None, alias="baseVersion")
    mode: AgentMode = "auto"
    conversation_id: str | None = Field(default=None, alias="conversationId")
    # 参考图 id（先调 free-ai 的 /api/ai/images/upload 获取）。
    # Agent 只透传 id，不接触图片字节；ReAct 决策 LLM 也不带图。
    image_ids: list[str] = Field(default_factory=list, alias="imageIds", max_length=4)

    # 默认跳过「本会话已成功用过的参考图」：反复调整时每轮重发图片会成倍烧 token，
    # 而上一轮产出的 schema 已经在上下文里，图的信息不必重复付一次钱。
    # 需要强制重发（例如要求「完全按截图重新生成」）时置 true。
    resend_images: bool = Field(default=False, alias="resendImages")


class AgentStep(BaseModel):
    index: int
    tool: str
    status: str
    detail: str | None = None
    latency_ms: int = 0


class AgentRun(BaseModel):
    id: str
    user_id: str = ""
    conversation_id: str | None = None
    goal: str
    page_id: str | None = None
    base_version: int | None = None
    status: str
    steps: list[AgentStep] = Field(default_factory=list)
    result: dict[str, Any] | None = None
    answer: str | None = None
    approval_required: bool = False
    saved_page_id: str | None = None
    published: bool = False
    created_at: str | None = None
    error: str | None = None


class AgentRunListRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100, alias="pageSize")
    status: str | None = None


class AgentConversation(BaseModel):
    id: str
    user_id: str
    title: str = ""
    page_id: str | None = None
    last_run_id: str | None = None
    created_at: str
    updated_at: str


class AgentMessage(BaseModel):
    id: str
    conversation_id: str
    run_id: str | None = None
    role: str
    content: str
    created_at: str
    # Snapshot of what this turn produced, so history stays readable without an
    # extra GET /runs/{run_id} per message. Mirrors run.result.agent.{kind,summary}.
    kind: str | None = None
    summary: dict[str, Any] | None = None
    run_status: str | None = None
    # 该轮带过的参考图 id。用途有两个：
    #   1) 让历史文本能标出「这轮附带过截图」，模型在后续调整里知道有图可依；
    #   2) 下一轮据此跳过重复发送（同一会话里已成功用过的图不再付第二次 token）。
    # 刻意不加 alias：本类其余字段（conversation_id / run_status …）都是 snake_case，
    # 且 conversation_store 用 model_dump_json() 落 Redis、model_validate() 读回，
    # 加 alias 会让读写两端的字段名对不上（构造时被当未知字段丢弃）。
    image_ids: list[str] = Field(default_factory=list)


class AgentConversationDetail(BaseModel):
    conversation: AgentConversation
    messages: list[AgentMessage] = Field(default_factory=list)
    last_run_status: str | None = None


class AgentConversationCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    title: str = Field(default="", max_length=200)
    page_id: str | None = Field(default=None, alias="pageId")


class AgentConversationListRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100, alias="pageSize")

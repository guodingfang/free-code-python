from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# auto 由模型判断；create/modify 是调用方明确表态，优先于模型。
AgentMode = Literal["auto", "create", "modify"]


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    goal: str = Field(min_length=1, max_length=4000)
    page_id: str | None = Field(default=None, alias="pageId")
    page_schema: dict[str, Any] | None = Field(default=None, alias="pageSchema")
    module_id: str | None = Field(default=None, alias="moduleId")
    # 页面版本号自 2026-12 起是语义化字符串（1.0.x）；这里同时兼容旧前端的整数。
    base_version: str | int | None = Field(default=None, alias="baseVersion")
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
    module_id: str | None = None
    # 页面版本号（语义化字符串 1.0.x，或旧前端的整数）
    base_version: str | int | None = None
    # 本轮带过的参考图 id。前端「查看这一轮结果」时可据此显示当轮配图。
    image_ids: list[str] = Field(default_factory=list)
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
    # 归档与软删都只打标记：Redis 里本来就带 30 天 TTL，标记让用户可整理列表，
    # 又不至于一次误点丢掉整段对话。
    archived: bool = False
    deleted: bool = False
    deleted_at: str | None = None
    # 一级分组（独立实体，见 AgentConversationGroup）；None 表示未分组。
    group_id: str | None = None


class AgentConversationGroup(BaseModel):
    """会话分组。用户私有，一级、无嵌套。"""

    id: str
    user_id: str
    name: str
    # 升序，决定左栏分组顺序；由 reorder 整体重写。
    sort_order: int = 0
    created_at: str
    updated_at: str


class AgentConversationGroupCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=50)


class AgentConversationGroupUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=50)


class AgentConversationGroupReorderRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=50)


class AgentConversationGroupDeleteRequest(BaseModel):
    id: str = Field(min_length=1)


class AgentConversationRenameRequest(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=200)


class AgentConversationArchiveRequest(BaseModel):
    id: str = Field(min_length=1)
    # 显式给值而不是「切换」：重放同一个请求结果一致，不会因为重复点击反复翻转。
    archived: bool = True


class AgentConversationMoveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1)
    # 允许显式 null（移回未分组）；与「字段缺省」不做区分，都表示移回未分组。
    group_id: str | None = Field(default=None, alias="groupId")


class AgentConversationDeleteRequest(BaseModel):
    id: str = Field(min_length=1)


class AgentMessageImage(BaseModel):
    """会话消息里附带的一张参考图（元数据快照，不含二进制）。

    形状刻意与 free-ai 的 ``AiImageVO`` 完全一致（camelCase），
    前端可以复用同一个 TS 类型同时接 ``/api/ai/images/detail`` 与本字段。

    存快照而不是读时回查：图片本身 7 天 TTL 后会被清掉，
    快照留着 filename / expiresAt 才能渲染「已过期：uimock.png」而不是一片空白。

    用 ``serialization_alias`` 而不是 ``alias``：字段名保持 snake_case，
    Python 侧构造与 Redis 往返都按字段名走（``model_dump_json`` 默认不用别名），
    只有对外的 ``model_dump(by_alias=True)`` 才输出驼峰。这样 mypy strict
    不会因为别名校验而认为构造参数是 ``imageId``。
    """

    image_id: str = Field(serialization_alias="imageId")
    filename: str | None = None
    content_type: str | None = Field(default=None, serialization_alias="contentType")
    size: int | None = None
    width: int | None = None
    height: int | None = None
    expires_at: str | None = Field(default=None, serialization_alias="expiresAt")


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
    # 给前端渲染用的元数据快照（id + 文件名 + 尺寸 + 过期时间）。
    # 与上面的 image_ids 并存：image_ids 是内部去重依据，images 是展示依据。
    images: list[AgentMessageImage] = Field(default_factory=list)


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
    # 只取某个分组；缺省表示全部（含未分组）。
    group_id: str | None = Field(default=None, alias="groupId")
    # 归档会话默认不出现在列表里，需要时显式打开。
    include_archived: bool = Field(default=False, alias="includeArchived")

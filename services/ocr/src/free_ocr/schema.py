"""HTTP 契约的请求/响应模型。

字段名刻意与 Java 侧 JSON 保持一致（camelCase），内部仍用 Python 命名；
序列化时 FastAPI 默认 ``by_alias=True``，因此响应体就是契约里的 camelCase。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# 契约只承诺这四种；jpg/tif 作为常见别名一并接受，统一归一为 jpeg/tiff。
_SUPPORTED_FORMATS = {"jpeg", "jpg", "png", "bmp", "tiff", "tif"}


class OcrRequest(BaseModel):
    """``POST /ocr`` 请求体。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    image: str = Field(description="图片内容的 base64，可带 data URL 前缀")
    format: str | None = Field(default=None, description="jpeg | png | bmp | tiff")
    lang: str | None = Field(default=None, description="识别语言，缺省用 FREE_OCR_LANG")
    return_bbox: bool = Field(default=True, description="是否返回行级 bbox")
    request_id: str | None = Field(
        default=None,
        alias="requestId",
        description="调用方请求 id，只用于排障，不回显",
    )

    @field_validator("image")
    @classmethod
    def _image_not_blank(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("image 不能为空")
        return value

    @field_validator("format")
    @classmethod
    def _format_supported(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if normalized not in _SUPPORTED_FORMATS:
            raise ValueError(f"不支持的图片格式：{value}")
        return normalized


class OcrLine(BaseModel):
    """单行识别结果。``box`` 为 ``[x1, y1, x2, y2]``，整数像素，原点左上。"""

    text: str
    confidence: float = Field(ge=0.0, le=1.0)
    box: list[int] = Field(default_factory=list)


class OcrResponse(BaseModel):
    """``POST /ocr`` 成功响应。"""

    model_config = ConfigDict(populate_by_name=True)

    engine: str
    engine_version: str = Field(alias="engineVersion")
    model: str
    text: str
    confidence: float = Field(ge=0.0, le=1.0)
    lines: list[OcrLine]
    # 预留给将来的表格/结构识别，当前恒为空数组，但字段必须存在。
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    duration_ms: int = Field(alias="durationMs")


class HealthResponse(BaseModel):
    """``GET /health``。未就绪时 status 为 warming/error，HTTP 状态码 503。"""

    status: Literal["ok", "warming", "error"]
    engine: str
    model: str
    warmed: bool
    detail: str | None = None


class VersionResponse(BaseModel):
    """``GET /version``。"""

    model_config = ConfigDict(populate_by_name=True)

    engine: str
    engine_version: str = Field(alias="engineVersion")
    model: str
    version: str


class ErrorResponse(BaseModel):
    """统一错误体：``{"code": int, "message": str, "detail": str | null}``。"""

    code: int
    message: str
    detail: str | None = None

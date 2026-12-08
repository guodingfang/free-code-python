"""FastAPI 入口：``POST /ocr``、``GET /health``、``GET /version``。

要点：
  * 引擎在 startup 时丢进**线程池**预热，不阻塞事件循环；加载失败只落状态，
    进程不退出（Java 拿到 503 会重试）。
  * 推理是同步 CPU 密集调用，同样走线程池；并发闸门用 ``threading.BoundedSemaphore``，
    拿不到立即 429，不排队。
  * ``create_app(engine=..., settings=...)`` 支持测试注入 FakeEngine，测试不需要真实模型。
  * 日志只记 bytes / pixels / lines / conf / duration_ms 与失败原因类型，
    绝不记录图片内容或识别文本。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import io
import logging
import re
import threading
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from typing import Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from PIL import Image, UnidentifiedImageError
from starlette.concurrency import run_in_threadpool

from free_ocr.config import Settings, get_settings
from free_ocr.engine import OcrEngine, OcrResultData, build_engine
from free_ocr.errors import (
    ApiError,
    EngineUnavailable,
    bad_request,
    payload_too_large,
    too_many,
    unauthorized,
)
from free_ocr.schema import (
    ErrorResponse,
    HealthResponse,
    OcrLine,
    OcrRequest,
    OcrResponse,
    VersionResponse,
)

logger = logging.getLogger(__name__)

SERVICE_NAME = "free-ocr"
_DEFAULT_VERSION = "0.1.0"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
# 允许调用方直接贴 data URL（"data:image/png;base64,..."），不因为它多带前缀就 422。
_DATA_URL_PREFIX = re.compile(r"^data:[^,]*;base64,", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")
_FORMAT_ALIASES = {"jpg": "jpeg", "tif": "tiff"}


def _service_version() -> str:
    try:
        return distribution_version(SERVICE_NAME)
    except PackageNotFoundError:
        return _DEFAULT_VERSION


SERVICE_VERSION = _service_version()


def _setup_logging(level: str) -> None:
    """标准库 logging，格式含时间与级别。已有 handler 时 basicConfig 是空操作。"""

    numeric = getattr(logging, str(level).upper(), logging.INFO)
    logging.basicConfig(
        level=numeric if isinstance(numeric, int) else logging.INFO,
        format=_LOG_FORMAT,
    )


def _health_snapshot(application: FastAPI) -> tuple[str, str]:
    """返回 (status, detail)。就绪 / 加载中 / 失败三态，供 /health 与 /ocr 共用。"""

    engine: OcrEngine = application.state.engine
    if engine.ready:
        return "ok", ""
    error = getattr(application.state, "warmup_error", None)
    if error:
        return "error", str(error)
    return "warming", "模型加载中"


async def _warmup(application: FastAPI) -> None:
    """在线程池里跑 ``engine.warmup()``，异常只记状态，不冒泡到事件循环。"""

    engine: OcrEngine = application.state.engine
    try:
        await run_in_threadpool(engine.warmup)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 预热失败是预期内的降级路径
        application.state.warmup_error = f"{type(exc).__name__}: {exc}"
        logger.warning("OCR 引擎预热异常 engine=%s reason=%s", engine.name, type(exc).__name__)
        return

    if not engine.ready:
        application.state.warmup_error = getattr(engine, "detail", "") or "引擎不可用"
        logger.warning(
            "OCR 引擎不可用 engine=%s reason=%s",
            engine.name,
            getattr(engine, "detail", "") or "not_ready",
        )
        return

    application.state.warmup_error = None
    logger.info(
        "OCR 引擎就绪 engine=%s version=%s model=%s",
        engine.name,
        engine.version,
        engine.model,
    )


def _require_token(
    request: Request,
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
) -> None:
    """``FREE_OCR_INTERNAL_TOKEN`` 非空时校验内部令牌，恒定时间比较防时序侧信道。"""

    expected = (request.app.state.settings.internal_token or "").strip()
    if not expected:
        return
    provided = x_internal_token or ""
    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        raise unauthorized("X-Internal-Token 缺失或不匹配")


@dataclass(frozen=True)
class _Outcome:
    """一次推理的产物 + 用于日志的计量字段（不含任何图片内容）。"""

    result: OcrResultData
    byte_size: int
    pixels: int


def _decode_base64(value: str) -> bytes:
    """base64 解码。失败一律 422/1001，不把原始串写进日志或响应。"""

    text = _DATA_URL_PREFIX.sub("", value.strip())
    text = _WHITESPACE.sub("", text)
    if not text:
        raise bad_request("image 为空", "base64 解码失败")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        logger.warning("OCR 请求失败 reason=base64_decode")
        raise bad_request("图片 base64 解码失败", "base64_decode_error") from exc
    if not raw:
        raise bad_request("图片内容为空", "base64 解码后长度为 0")
    return raw


def _resolve_format(requested: str | None, pil_format: str | None) -> str:
    """请求里的 format 优先；缺省时回落到 Pillow 探测到的格式，再回落到 png。"""

    if requested:
        return _FORMAT_ALIASES.get(requested, requested)
    detected = (pil_format or "").lower()
    return _FORMAT_ALIASES.get(detected, detected or "png")


def _prepare_image(raw: bytes, fmt: str | None, max_pixels: int) -> tuple[bytes, int, str]:
    """校验并规范化图片：只读 header 拿尺寸，不 load 全图，不写临时文件。

    返回 (交给引擎的 PNG 字节, 像素数, 归一化格式)。多帧 TIFF 只处理第一帧
    （``Image.open`` 默认就停在第一帧，这里不 seek，也不报错）。
    """

    pixels = 0
    resolved = "png"
    try:
        with Image.open(io.BytesIO(raw)) as source:
            width, height = source.size
            if width <= 0 or height <= 0:
                raise bad_request("图片无法识别尺寸", "尺寸为 0")
            pixels = int(width) * int(height)
            if pixels > max_pixels:
                raise payload_too_large(f"图片像素 {pixels} 超过上限 {max_pixels}")
            resolved = _resolve_format(fmt, source.format)
            # 统一转 RGB 再编码成内存 PNG：不写磁盘、无损、引擎侧解码最快。
            buffer = io.BytesIO()
            source.convert("RGB").save(buffer, format="PNG")
            prepared = buffer.getvalue()
    except ApiError:
        raise
    except UnidentifiedImageError as exc:
        logger.warning("OCR 请求失败 reason=image_decode")
        raise bad_request("图片无法识别尺寸", "无法解析图片头") from exc
    except Image.DecompressionBombError as exc:
        logger.warning("OCR 请求失败 reason=decompression_bomb")
        raise payload_too_large("图片像素超过安全上限") from exc
    except OSError as exc:
        logger.warning("OCR 请求失败 reason=image_decode")
        raise bad_request("图片无法识别尺寸", type(exc).__name__) from exc
    return prepared, pixels, resolved


def _recognize(engine: OcrEngine, settings: Settings, payload: OcrRequest) -> _Outcome:
    """同步识别流程（字节校验 → 图片校验 → 引擎推理），由线程池执行。"""

    raw = _decode_base64(payload.image)
    if len(raw) > settings.max_image_bytes:
        raise payload_too_large(f"图片字节 {len(raw)} 超过上限 {settings.max_image_bytes}")

    prepared, pixels, fmt = _prepare_image(raw, payload.format, settings.max_pixels)
    lang = (payload.lang or settings.lang or "ch").strip() or "ch"

    try:
        result = engine.recognize(prepared, fmt, lang, payload.return_bbox)
    except EngineUnavailable:
        raise
    except Exception as exc:  # 推理异常对上游统一按可重试处理
        logger.warning("OCR 引擎推理异常 engine=%s reason=%s", engine.name, type(exc).__name__)
        raise EngineUnavailable(f"推理异常（{type(exc).__name__}）") from exc

    return _Outcome(result=result, byte_size=len(raw), pixels=pixels)


def create_app(
    engine: OcrEngine | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    """应用工厂。测试用 ``create_app(FakeEngine(), Settings(...))`` 完全隔离模型。"""

    cfg = settings or get_settings()
    _setup_logging(cfg.log_level)
    ocr_engine = engine if engine is not None else build_engine(cfg)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> Any:
        logger.info(
            "free-ocr 启动 engine=%s port=%s concurrency=%s max_image_bytes=%s max_pixels=%s",
            ocr_engine.name,
            cfg.app_port,
            cfg.max_concurrency,
            cfg.max_image_bytes,
            cfg.max_pixels,
        )
        if (cfg.internal_token or "").strip():
            logger.info("内部鉴权已开启（X-Internal-Token 必填）")
        else:
            logger.info("未配置 FREE_OCR_INTERNAL_TOKEN：/ocr 不做鉴权（仅限内网）")

        application.state.warmup_started = True
        warmup_task = asyncio.create_task(_warmup(application), name="free-ocr-warmup")
        try:
            yield
        finally:
            # 预热线程不可中断，取消只停止等待；模型加载完成与否都不影响进程退出。
            warmup_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await warmup_task

    application = FastAPI(
        title="free-ocr",
        version=SERVICE_VERSION,
        description=(
            "无状态 OCR 推理服务：图片字节 → 文本/行/置信度。"
            "不连数据库、不写磁盘、不发外部请求。"
        ),
        lifespan=lifespan,
    )

    # 状态在 create_app 里就位（而不是只在 lifespan 里），这样不带 lifespan 的
    # TestClient（或 ASGI 探针）也能直接命中路由。
    application.state.settings = cfg
    application.state.engine = ocr_engine
    application.state.semaphore = threading.BoundedSemaphore(max(1, int(cfg.max_concurrency)))
    application.state.warmup_started = False
    # 先落到有注解的本地变量再挂到 state：直接写 `state.x: T = ...` 会被 mypy 判成
    # 「给非 self 属性声明类型」（misc），而裸赋 None 又会被推断成 None 类型。
    warmup_error: str | None = None
    application.state.warmup_error = warmup_error

    @application.exception_handler(ApiError)
    async def _handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        logger.warning(
            "OCR 请求失败 status=%s code=%s reason=%s",
            exc.status_code,
            exc.code,
            exc.detail or exc.message,
        )
        content: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.detail:
            content["detail"] = exc.detail
        return JSONResponse(status_code=exc.status_code, content=content)

    @application.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        # 只回显字段位置与错误类型，绝不回显 input（image 是整张图的 base64）。
        detail = "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', ()))}: {error.get('msg', '')}"
            for error in exc.errors()
        )
        logger.warning("OCR 请求失败 status=422 code=1001 reason=request_validation")
        return JSONResponse(
            status_code=422,
            content={"code": 1001, "message": "请求体非法", "detail": detail[:500]},
        )

    @application.get(
        "/health",
        response_model=HealthResponse,
        responses={503: {"model": HealthResponse}},
        tags=["ops"],
    )
    def health(request: Request) -> JSONResponse:
        engine_impl: OcrEngine = request.app.state.engine
        status_text, detail = _health_snapshot(request.app)
        body = HealthResponse(
            status=status_text,
            engine=engine_impl.name,
            model=engine_impl.model,
            warmed=engine_impl.ready,
            detail=detail or None,
        )
        return JSONResponse(
            status_code=200 if status_text == "ok" else 503,
            content=body.model_dump(by_alias=True, exclude_none=True),
        )

    @application.get("/version", response_model=VersionResponse, tags=["ops"])
    def version(request: Request) -> VersionResponse:
        engine_impl: OcrEngine = request.app.state.engine
        return VersionResponse(
            engine=engine_impl.name,
            engine_version=engine_impl.version,
            model=engine_impl.model,
            version=SERVICE_VERSION,
        )

    @application.post(
        "/ocr",
        response_model=OcrResponse,
        responses={
            401: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        dependencies=[Depends(_require_token)],
        tags=["ocr"],
    )
    async def ocr(payload: OcrRequest, request: Request) -> OcrResponse:
        engine_impl: OcrEngine = request.app.state.engine
        cfg_impl: Settings = request.app.state.settings
        if not engine_impl.ready:
            raise EngineUnavailable(
                getattr(engine_impl, "detail", "") or "模型加载中或加载失败"
            )

        semaphore: threading.BoundedSemaphore = request.app.state.semaphore
        started = time.perf_counter()
        if not semaphore.acquire(blocking=False):
            # 不排队：单次推理几百毫秒，排队会把上游的读超时变成雪崩。
            logger.info("OCR 并发已满 max_concurrency=%s", cfg_impl.max_concurrency)
            raise too_many(cfg_impl.max_concurrency)
        try:
            outcome = await run_in_threadpool(_recognize, engine_impl, cfg_impl, payload)
        finally:
            semaphore.release()

        duration_ms = max(0, int((time.perf_counter() - started) * 1000))
        result = outcome.result
        lines = [
            OcrLine(
                text=line.text,
                confidence=line.confidence,
                box=list(line.box) if payload.return_bbox else [],
            )
            for line in result.lines
        ]
        logger.info(
            "OCR 完成 bytes=%d pixels=%d lines=%d conf=%.3f duration_ms=%d",
            outcome.byte_size,
            outcome.pixels,
            len(lines),
            result.confidence,
            duration_ms,
        )
        return OcrResponse(
            engine=engine_impl.name,
            engine_version=engine_impl.version,
            model=engine_impl.model,
            text=result.text,
            confidence=result.confidence,
            lines=lines,
            blocks=list(result.blocks),
            duration_ms=duration_ms,
        )

    return application


# 模块级 app 供 `uvicorn free_ocr.main:app` / `free-ocr` 使用。这里只构造对象，
# 不 import 任何 OCR 依赖；真正的模型加载发生在 lifespan 的线程池里。
app = create_app()


def main() -> None:
    """控制台入口：``free-ocr`` 或 ``python -m free_ocr.main``。

    端口以 ``FREE_OCR_APP_PORT`` 为唯一来源，避免 Dockerfile / compose / 命令行三处
    各写一个端口。开发时也可直接用 ``uvicorn free_ocr.main:app --port 8086``。
    """

    import uvicorn

    cfg = get_settings()
    uvicorn.run("free_ocr.main:app", host="0.0.0.0", port=cfg.app_port, reload=False)


if __name__ == "__main__":
    main()

"""HTTP 契约测试：用 FakeEngine 注入，完全不依赖真实模型。"""

from __future__ import annotations

import base64
import io

from fastapi.testclient import TestClient
from PIL import Image

from free_ocr.config import Settings
from free_ocr.engine import NullEngine, OcrLineData, OcrResultData
from free_ocr.main import create_app


def _png(width: int = 32, height: int = 32) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (250, 250, 250)).save(buffer, format="PNG")
    return buffer.getvalue()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _settings(**overrides: object) -> Settings:
    """显式给全所有字段：不读 .env、不受宿主环境变量影响。"""

    base: dict[str, object] = {
        "app_port": 8086,
        "engine": "none",
        "model_dir": "",
        "lang": "ch",
        "max_concurrency": 2,
        "max_image_bytes": 10_485_760,
        "max_pixels": 40_000_000,
        "internal_token": "",
        "log_level": "WARNING",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[arg-type]


class FakeEngine:
    """固定返回两行，用来验证契约；box 恒给，方便测 return_bbox=false 的裁剪。"""

    name = "fake"
    version = "0.0.1"
    model = "fake-model"

    def __init__(self, ready: bool = True) -> None:
        self._ready = ready
        self.detail = "" if ready else "模型加载中"
        self.calls: list[tuple[int, str, str, bool]] = []

    @property
    def ready(self) -> bool:
        return self._ready

    def warmup(self) -> None:
        return None

    def recognize(self, image: bytes, fmt: str, lang: str, with_bbox: bool) -> OcrResultData:
        self.calls.append((len(image), fmt, lang, with_bbox))
        return OcrResultData(
            text="第一行\n第二行",
            confidence=0.93,
            lines=[
                OcrLineData(text="第一行", confidence=0.95, box=[10, 20, 300, 45]),
                OcrLineData(text="第二行", confidence=0.91, box=[10, 50, 300, 75]),
            ],
        )


def _client(
    engine: FakeEngine | NullEngine | None = None,
    settings: Settings | None = None,
) -> TestClient:
    application = create_app(
        engine=engine if engine is not None else FakeEngine(),
        settings=settings or _settings(),
    )
    return TestClient(application)


def _body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "image": _b64(_png()),
        "format": "png",
        "lang": "ch",
        "return_bbox": True,
        "requestId": "req-1",
    }
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------- 正常路径


def test_ocr_ok_contract() -> None:
    engine = FakeEngine()
    with _client(engine) as client:
        response = client.post("/ocr", json=_body())

    assert response.status_code == 200
    data = response.json()
    assert data["engine"] == "fake"
    assert data["engineVersion"] == "0.0.1"
    assert data["model"] == "fake-model"
    assert data["text"] == "第一行\n第二行"
    assert data["confidence"] == 0.93
    assert data["blocks"] == []
    assert isinstance(data["durationMs"], int) and data["durationMs"] >= 0
    assert data["lines"] == [
        {"text": "第一行", "confidence": 0.95, "box": [10, 20, 300, 45]},
        {"text": "第二行", "confidence": 0.91, "box": [10, 50, 300, 75]},
    ]
    # 引擎收到的是规范化后的 PNG、请求里的 lang，并被告知需要 bbox。
    assert engine.calls
    assert engine.calls[0][1] == "png"
    assert engine.calls[0][2] == "ch"
    assert engine.calls[0][3] is True


def test_return_bbox_false_strips_boxes() -> None:
    engine = FakeEngine()
    with _client(engine) as client:
        response = client.post("/ocr", json=_body(return_bbox=False))

    assert response.status_code == 200
    data = response.json()
    assert [line["box"] for line in data["lines"]] == [[], []]
    assert [line["text"] for line in data["lines"]] == ["第一行", "第二行"]
    # 引擎仍然拿到 with_bbox=False，便于将来省掉后处理开销。
    assert engine.calls[0][3] is False


def test_data_url_prefix_is_accepted() -> None:
    with _client() as client:
        response = client.post(
            "/ocr", json=_body(image="data:image/png;base64," + _b64(_png()))
        )
    assert response.status_code == 200


def test_multi_frame_tiff_uses_first_frame() -> None:
    frames = [
        Image.new("RGB", (16, 16), (255, 255, 255)),
        Image.new("RGB", (16, 16), (0, 0, 0)),
    ]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="TIFF", save_all=True, append_images=frames[1:])
    with _client() as client:
        response = client.post("/ocr", json=_body(image=_b64(buffer.getvalue()), format="tiff"))
    assert response.status_code == 200


def test_health_and_version() -> None:
    with _client() as client:
        health = client.get("/health")
        version = client.get("/version")

    assert health.status_code == 200
    assert health.json() == {
        "status": "ok",
        "engine": "fake",
        "model": "fake-model",
        "warmed": True,
    }
    assert version.status_code == 200
    assert version.json() == {
        "engine": "fake",
        "engineVersion": "0.0.1",
        "model": "fake-model",
        "version": "0.1.0",
    }


# --------------------------------------------------------------------- 422 / 413


def test_invalid_json_and_missing_image_are_422() -> None:
    with _client() as client:
        broken = client.post(
            "/ocr",
            content=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        missing = client.post("/ocr", json={"format": "png"})
        blank = client.post("/ocr", json=_body(image="   "))
        bad_format = client.post("/ocr", json=_body(format="webp"))

    for response in (broken, missing, blank, bad_format):
        assert response.status_code == 422
        assert response.json()["code"] == 1001


def test_invalid_base64_is_422() -> None:
    with _client() as client:
        response = client.post("/ocr", json=_body(image="!!!not-base64!!!"))
    assert response.status_code == 422
    assert response.json()["code"] == 1001


def test_oversized_bytes_is_413() -> None:
    with _client(settings=_settings(max_image_bytes=16)) as client:
        response = client.post("/ocr", json=_body())
    assert response.status_code == 413
    assert response.json()["code"] == 1001


def test_oversized_pixels_is_413() -> None:
    # 32x32 = 1024 像素，把上限压到 16 就能用真实小图触发。
    with _client(settings=_settings(max_pixels=16)) as client:
        response = client.post("/ocr", json=_body())
    assert response.status_code == 413
    assert response.json()["code"] == 1001


# --------------------------------------------------------------------- 401 / 503 / 429


def test_internal_token_required_when_configured() -> None:
    with _client(settings=_settings(internal_token="s3cret")) as client:
        missing = client.post("/ocr", json=_body())
        wrong = client.post("/ocr", json=_body(), headers={"X-Internal-Token": "nope"})
        correct = client.post("/ocr", json=_body(), headers={"X-Internal-Token": "s3cret"})

    assert missing.status_code == 401
    assert missing.json()["code"] == 1002
    assert wrong.status_code == 401
    assert correct.status_code == 200


def test_engine_not_ready_returns_503() -> None:
    engine = FakeEngine(ready=False)
    with _client(engine) as client:
        ocr = client.post("/ocr", json=_body())
        health = client.get("/health")

    assert ocr.status_code == 503
    assert ocr.json()["code"] == 1203
    assert health.status_code == 503
    assert health.json()["warmed"] is False
    assert health.json()["status"] in ("warming", "error")


def test_null_engine_returns_503() -> None:
    with _client(NullEngine("未安装 rapidocr-onnxruntime")) as client:
        ocr = client.post("/ocr", json=_body())
        health = client.get("/health")

    assert ocr.status_code == 503
    assert ocr.json()["code"] == 1203
    assert health.status_code == 503
    assert health.json()["warmed"] is False
    assert health.json()["engine"] == "none"


def test_concurrency_full_returns_429() -> None:
    with _client(settings=_settings(max_concurrency=1)) as client:
        semaphore = client.app.state.semaphore
        # 手工占满唯一一个并发位，模拟「上一次推理还没结束」。
        assert semaphore.acquire(blocking=False)
        try:
            busy = client.post("/ocr", json=_body())
        finally:
            semaphore.release()

        assert busy.status_code == 429
        assert busy.json()["code"] == 1200

        # 位子还回去以后必须恢复正常，证明 429 分支没有泄漏信号量。
        recovered = client.post("/ocr", json=_body())
        assert recovered.status_code == 200

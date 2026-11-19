"""OCR 引擎层：协议 + RapidOCR / PaddleOCR / 空引擎实现。

三条硬约束：
  1. **延迟 import**。rapidocr / paddleocr 都是重依赖，而且内网镜像里很可能没装。
     模块 import 期只碰标准库，缺依赖时服务照样能起来，只是 ``/health`` 与 ``/ocr``
     返回 503（Java 按可重试处理）。
  2. **不保证线程安全的引擎用 ``threading.Lock`` 串行化**。推理本身是 CPU 密集的
     同步调用，由 HTTP 层丢进线程池执行；并发闸门在 main 里用 BoundedSemaphore。
  3. **结果解析要防御**。同一个小版本升级就可能把结构从 ``(result, elapse)``
     改成别的，行项也可能带浮点坐标、numpy 数组或 None。
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import io
import logging
import math
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol

from free_ocr.config import Settings
from free_ocr.errors import EngineUnavailable

logger = logging.getLogger(__name__)


@dataclass
class OcrLineData:
    """单行识别结果（引擎层的裸数据，与 HTTP schema 解耦）。"""

    text: str
    confidence: float
    box: list[int] = field(default_factory=list)


@dataclass
class OcrResultData:
    """一次推理的完整结果。``blocks`` 恒为空，预留给将来的表格/结构识别。"""

    text: str
    confidence: float
    lines: list[OcrLineData] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)


class OcrEngine(Protocol):
    """引擎协议。HTTP 层只依赖这五个成员，测试可注入 FakeEngine。"""

    name: str
    version: str
    model: str

    @property
    def ready(self) -> bool:
        """模型是否已加载完成、可以接受请求。"""

    def warmup(self) -> None:
        """同步加载模型。由 startup 在线程池里调用，失败不能抛到事件循环外。"""

    def recognize(
        self,
        image: bytes,
        fmt: str,
        lang: str,
        with_bbox: bool,
    ) -> OcrResultData:
        """对一张已校验过的图片做识别。"""


# --------------------------------------------------------------------------- 工具


def _clamp_confidence(value: Any) -> float:
    """置信度统一收敛到 [0, 1]；非法值按 0 处理，避免 NaN 进入 JSON。"""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(number):
        return 0.0
    return max(0.0, min(1.0, number))


def _flatten_points(points: Any) -> list[float]:
    """把 4 点坐标（``[[x, y], ...]``）、扁平 8 数字或 numpy 数组压成一维浮点列表。"""

    flat: list[float] = []

    def walk(node: Any) -> None:
        if node is None:
            return
        tolist = getattr(node, "tolist", None)
        if callable(tolist):  # numpy.ndarray
            walk(tolist())
            return
        if isinstance(node, (list, tuple)):
            for child in node:
                walk(child)
            return
        try:
            flat.append(float(node))
        except (TypeError, ValueError):
            return

    walk(points)
    return flat


def quad_to_box(points: Any) -> list[int]:
    """4 点坐标 → 外接矩形 ``[x1, y1, x2, y2]``（整数像素，已裁掉负值）。

    引擎返回的可能是任意顺序的四边形（含旋转框），统一取 min/max 得到轴对齐外接矩形：
    Java 侧只需要能定位、能高亮，不需要还原旋转角度。
    """

    coords = _flatten_points(points)
    if len(coords) < 4:
        return []
    xs = coords[0::2]
    ys = coords[1::2]
    return [
        max(0, round(min(xs))),
        max(0, round(min(ys))),
        max(0, round(max(xs))),
        max(0, round(max(ys))),
    ]


def _package_version(distribution: str, fallback: str = "unknown") -> str:
    """读取已安装发行版版本号；没安装时给 fallback，不抛异常。"""

    try:
        return importlib.metadata.version(distribution)
    except Exception:  # noqa: BLE001 - 缺依赖/元数据损坏都不该影响启动
        return fallback


def _module_available(module: str) -> bool:
    """只探测模块是否存在，不真正 import（import 会在 warmup 里做）。"""

    try:
        return importlib.util.find_spec(module) is not None
    except Exception:  # noqa: BLE001
        return False


def _to_bgr_array(image: bytes) -> Any:
    """图片字节 → BGR ndarray（两个引擎的 ndarray 输入都按 BGR 解释）。

    不写临时文件：解码后直接交给引擎，避免磁盘 IO 与并发写同名文件的竞态。
    """

    try:
        import numpy as np
        from PIL import Image
    except Exception as exc:  # 缺 Pillow/numpy 同样按引擎不可用处理
        raise EngineUnavailable(f"缺少 Pillow/numpy（{type(exc).__name__}）") from exc

    with Image.open(io.BytesIO(image)) as handle:
        rgb = np.asarray(handle.convert("RGB"))
    return np.ascontiguousarray(rgb[:, :, ::-1])


def _build_result(lines: list[OcrLineData]) -> OcrResultData:
    """把行结果拼成整体结果：正文按行拼接，整体置信度取行均值。"""

    meaningful = [line for line in lines if line.text]
    text = "\n".join(line.text for line in meaningful)
    if not meaningful:
        return OcrResultData(text="", confidence=0.0, lines=lines, blocks=[])
    average = sum(line.confidence for line in meaningful) / len(meaningful)
    return OcrResultData(
        text=text,
        confidence=_clamp_confidence(average),
        lines=lines,
        blocks=[],
    )


def _line_from_triplet(box: Any, text: Any, score: Any) -> OcrLineData | None:
    """``[box, text, score]`` 的宽松解析；text 为空/非字符串时保留空行但不算正文。"""

    if text is None:
        text_value = ""
    else:
        text_value = str(text)
    if not text_value.strip():
        return None
    return OcrLineData(
        text=text_value,
        confidence=_clamp_confidence(score),
        box=quad_to_box(box),
    )


def _lines_from_triplets(items: Any) -> list[OcrLineData]:
    """兼容 ``[box, text, score]`` 三元组、以及带 box/text/score 键的 dict。"""

    lines: list[OcrLineData] = []
    if items is None:
        return lines
    for item in items:
        if isinstance(item, dict):
            box = item.get("box", item.get("points", item.get("dt_box")))
            text = item.get("text", item.get("rec_text"))
            score = item.get("score", item.get("confidence"))
        elif isinstance(item, (list, tuple)) and len(item) >= 3:
            box, text, score = item[0], item[1], item[2]
        else:
            continue
        line = _line_from_triplet(box, text, score)
        if line is not None:
            lines.append(line)
    return lines


def parse_rapid_output(output: Any) -> list[OcrLineData]:
    """解析 RapidOCR 返回值。

    已知形态：
      * ``(result, elapse)`` 元组，``result`` 可能是 ``None``；
      * ``result`` 是 ``[[box, text, score], ...]``；
      * 新版本返回带 ``txts``/``scores``/``boxes`` 属性的结果对象。
    """

    result = output
    if isinstance(output, tuple):
        result = output[0] if output else None
    if result is None:
        return []

    if hasattr(result, "txts"):
        boxes = getattr(result, "boxes", None)
        txts = getattr(result, "txts", None) or []
        scores = getattr(result, "scores", None) or []
        return _lines_from_triplets(list(zip(boxes or [None] * len(txts), txts, scores)))

    if isinstance(result, dict):
        result = result.get("result", result.get("data"))

    if not isinstance(result, (list, tuple)):
        return []
    return _lines_from_triplets(result)


def parse_paddle_output(output: Any) -> list[OcrLineData]:
    """解析 PaddleOCR 返回值。

    老版本是 ``[[box, (text, score)], ...]`` 再包一层按图分组；新版本可能返回
    带 ``rec_texts``/``rec_scores``/``rec_polys`` 的 dict。这里用递归 + 形态识别兜住。
    """

    lines: list[OcrLineData] = []
    if output is None:
        return lines

    def walk(node: Any) -> None:
        tolist = getattr(node, "tolist", None)
        if callable(tolist):
            walk(tolist())
            return
        if node is None:
            return
        if isinstance(node, dict):
            texts = node.get("rec_texts") or []
            scores = node.get("rec_scores") or []
            polys = node.get("rec_polys") or node.get("dt_polys") or []
            boxes = polys or [None] * len(texts)
            lines.extend(_lines_from_triplets(list(zip(boxes, texts, scores))))
            return
        if isinstance(node, (list, tuple)):
            if _looks_like_paddle_line(node):
                line = _line_from_triplet(node[0], node[1][0], node[1][1])
                if line is not None:
                    lines.append(line)
                return
            for child in node:
                walk(child)

    walk(output)
    return lines


def _looks_like_paddle_line(node: Any) -> bool:
    """``[box, (text, score)]``：第二个元素是 (str, 数值) 二元组。"""

    if not isinstance(node, (list, tuple)) or len(node) != 2:
        return False
    payload = node[1]
    if not isinstance(payload, (list, tuple)) or len(payload) != 2:
        return False
    return isinstance(payload[0], str)


# --------------------------------------------------------------------------- 实现


class _BaseEngine:
    """共享骨架：状态位 + 推理锁。子类只需实现 ``warmup`` 与 ``recognize``。"""

    name = ""
    version = ""
    model = ""

    def __init__(self) -> None:
        # RapidOCR/PaddleOCR 实例不保证线程安全，所有调用串行化。
        self._lock = threading.Lock()
        self._ready = False
        self._impl: Any = None
        # 给 /health 用的可读原因（不含任何图片内容）。
        self.detail = ""

    @property
    def ready(self) -> bool:
        return self._ready


class NullEngine(_BaseEngine):
    """不加载任何模型：引擎被配置为 none、依赖缺失或配置了未知引擎时使用。"""

    name = "none"
    version = ""
    model = ""

    def __init__(self, detail: str = "OCR 引擎未启用") -> None:
        super().__init__()
        self.detail = detail

    def warmup(self) -> None:
        logger.warning("OCR 引擎不可用：%s", self.detail)

    def recognize(
        self,
        image: bytes,
        fmt: str,
        lang: str,
        with_bbox: bool,
    ) -> OcrResultData:
        raise EngineUnavailable(self.detail)


class RapidOcrEngine(_BaseEngine):
    """RapidOCR（onnxruntime 版）。模型默认 PP-OCRv4，可通过 model_dir 覆盖。"""

    name = "rapidocr"
    model = "pp-ocrv4"
    _DISTRIBUTION = "rapidocr-onnxruntime"
    _MODULE = "rapidocr_onnxruntime"

    def __init__(self, model_dir: str = "", model: str = "pp-ocrv4") -> None:
        super().__init__()
        self._model_dir = model_dir
        self.model = model
        self.version = _package_version(self._DISTRIBUTION, fallback="unknown")

    def warmup(self) -> None:
        with self._lock:
            if self._ready:
                return
            try:
                from rapidocr_onnxruntime import RapidOCR
            except Exception as exc:  # noqa: BLE001 - 缺依赖是正常降级路径
                self.detail = f"未安装 rapidocr-onnxruntime（{type(exc).__name__}）"
                logger.warning("OCR 引擎依赖缺失 engine=%s reason=%s", self.name, type(exc).__name__)
                return
            try:
                kwargs: dict[str, Any] = {}
                if self._model_dir:
                    kwargs["model_dir"] = self._model_dir
                try:
                    implementation = RapidOCR(**kwargs)
                except TypeError:
                    # 部分小版本不接受 model_dir，退回镜像内置的默认模型目录。
                    logger.warning("RapidOCR 不接受 model_dir 参数，改用默认模型目录")
                    implementation = RapidOCR()
            except Exception as exc:  # noqa: BLE001 - 加载失败只置状态，不退出进程
                self.detail = f"模型加载失败（{type(exc).__name__}）"
                logger.warning("OCR 引擎加载失败 engine=%s reason=%s", self.name, type(exc).__name__)
                return
            self._impl = implementation
            self._ready = True
            self.version = _package_version(self._DISTRIBUTION, fallback=self.version)
            self.detail = ""

    def recognize(
        self,
        image: bytes,
        fmt: str,
        lang: str,
        with_bbox: bool,
    ) -> OcrResultData:
        if not self._ready or self._impl is None:
            raise EngineUnavailable(self.detail or "RapidOCR 引擎未就绪")
        array = _to_bgr_array(image)
        with self._lock:
            output = self._impl(array)
        return _build_result(parse_rapid_output(output))


class PaddleOcrEngine(_BaseEngine):
    """PaddleOCR。构造参数在不同 2.x 版本里变动过，这里做参数降级。"""

    name = "paddleocr"
    model = "pp-ocrv4"
    _DISTRIBUTION = "paddleocr"
    _MODULE = "paddleocr"

    def __init__(self, model_dir: str = "", lang: str = "ch", model: str = "pp-ocrv4") -> None:
        super().__init__()
        self._model_dir = model_dir
        self._lang = lang or "ch"
        self.model = model
        self.version = _package_version(self._DISTRIBUTION, fallback="unknown")

    def warmup(self) -> None:
        with self._lock:
            if self._ready:
                return
            try:
                from paddleocr import PaddleOCR
            except Exception as exc:  # noqa: BLE001 - 缺依赖是正常降级路径
                self.detail = f"未安装 paddleocr（{type(exc).__name__}）"
                logger.warning("OCR 引擎依赖缺失 engine=%s reason=%s", self.name, type(exc).__name__)
                return
            try:
                implementation = self._create(PaddleOCR)
            except Exception as exc:  # noqa: BLE001
                self.detail = f"模型加载失败（{type(exc).__name__}）"
                logger.warning("OCR 引擎加载失败 engine=%s reason=%s", self.name, type(exc).__name__)
                return
            self._impl = implementation
            self._ready = True
            self.version = _package_version(self._DISTRIBUTION, fallback=self.version)
            self.detail = ""

    def _create(self, factory: Any) -> Any:
        """按「参数最全 → 逐项回退」的顺序构造，兼容 2.7/2.8/3.x 的签名差异。"""

        kwargs: dict[str, Any] = {"lang": self._lang}
        if self._model_dir:
            kwargs["det_model_dir"] = self._model_dir
            kwargs["rec_model_dir"] = self._model_dir
        attempts = [
            {**kwargs, "use_angle_cls": True, "show_log": False},
            {**kwargs, "use_angle_cls": True},
            kwargs,
        ]
        last_error: Exception | None = None
        for candidate in attempts:
            try:
                return factory(**candidate)
            except TypeError as exc:
                last_error = exc
                continue
        raise last_error or RuntimeError("PaddleOCR 构造失败")

    def recognize(
        self,
        image: bytes,
        fmt: str,
        lang: str,
        with_bbox: bool,
    ) -> OcrResultData:
        if not self._ready or self._impl is None:
            raise EngineUnavailable(self.detail or "PaddleOCR 引擎未就绪")
        array = _to_bgr_array(image)
        with self._lock:
            try:
                output = self._impl.ocr(array, cls=True)
            except TypeError:
                # 3.x 去掉了 cls 参数。
                output = self._impl.ocr(array)
        return _build_result(parse_paddle_output(output))


def build_engine(config: Settings | str | None = None) -> OcrEngine:
    """按配置构造引擎。

    也接受 ``build_engine("none")`` 这种字符串写法，方便测试与脚本直接用。
    重依赖缺失时不抛异常，返回 ``NullEngine``，让 /health、/ocr 走 503 而不是启动失败。
    """

    if isinstance(config, str):
        kind, model_dir, lang = config, "", "ch"
    elif config is None:
        kind, model_dir, lang = "rapidocr", "", "ch"
    else:
        kind = config.engine
        model_dir = config.model_dir
        lang = config.lang

    name = (kind or "").strip().lower()
    if name in ("", "none", "null", "off"):
        return NullEngine("FREE_OCR_ENGINE=none，OCR 引擎未启用")

    if name in ("rapidocr", "rapid_ocr"):
        if not _module_available(RapidOcrEngine._MODULE):
            logger.warning(
                "未安装 rapidocr-onnxruntime，OCR 引擎不可用（pip install 'free-ocr[rapidocr]'）"
            )
            return NullEngine("未安装 rapidocr-onnxruntime")
        return RapidOcrEngine(model_dir=model_dir)

    if name in ("paddleocr", "paddle"):
        if not _module_available(PaddleOcrEngine._MODULE):
            logger.warning("未安装 paddleocr，OCR 引擎不可用（pip install 'free-ocr[paddle]'）")
            return NullEngine("未安装 paddleocr")
        return PaddleOcrEngine(model_dir=model_dir, lang=lang)

    logger.warning("未知的 OCR 引擎配置 engine=%s，退化为不可用引擎", kind)
    return NullEngine(f"未知引擎配置 {kind!r}")

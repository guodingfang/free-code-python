"""引擎层单元测试：空引擎、工厂降级、4 点坐标 → 外接矩形、第三方返回解析。"""

from __future__ import annotations

import builtins
import importlib.util

import pytest

from free_ocr.config import Settings
from free_ocr.engine import (
    NullEngine,
    OcrLineData,
    PaddleOcrEngine,
    RapidOcrEngine,
    build_engine,
    parse_paddle_output,
    parse_rapid_output,
    quad_to_box,
)
from free_ocr.errors import EngineUnavailable

BOX = [[10, 20], [300, 20], [300, 45], [10, 45]]


def _settings(**overrides: object) -> Settings:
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


def test_null_engine_is_never_ready() -> None:
    engine = NullEngine()
    assert engine.ready is False
    engine.warmup()  # 预热不抛异常，只打 WARNING
    assert engine.ready is False
    with pytest.raises(EngineUnavailable):
        engine.recognize(b"", "png", "ch", True)


def test_build_engine_none() -> None:
    assert isinstance(build_engine("none"), NullEngine)
    assert isinstance(build_engine(" NONE "), NullEngine)
    assert isinstance(build_engine(""), NullEngine)
    assert isinstance(build_engine(_settings(engine="none")), NullEngine)
    assert isinstance(build_engine(_settings(engine="unknown-engine")), NullEngine)


@pytest.mark.parametrize(
    ("kind", "module", "engine_type"),
    [
        ("rapidocr", "rapidocr_onnxruntime", RapidOcrEngine),
        ("paddleocr", "paddleocr", PaddleOcrEngine),
    ],
)
def test_build_engine_degrades_when_dependency_missing(
    kind: str,
    module: str,
    engine_type: type,
) -> None:
    engine = build_engine(_settings(engine=kind))
    if importlib.util.find_spec(module) is None:
        assert isinstance(engine, NullEngine)
        assert engine.ready is False
    else:
        assert isinstance(engine, engine_type)


def test_rapid_engine_warmup_is_graceful_without_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name.startswith("rapidocr"):
            raise ImportError("rapidocr 未安装（测试模拟）")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", fake_import)
    engine = RapidOcrEngine()
    engine.warmup()  # 缺依赖不抛异常，只置状态
    assert engine.ready is False
    assert "rapidocr" in engine.detail
    with pytest.raises(EngineUnavailable):
        engine.recognize(b"not-an-image", "png", "ch", True)


def test_quad_to_box_four_points() -> None:
    assert quad_to_box(BOX) == [10, 20, 300, 45]
    # 顺序打乱 + 浮点坐标：取 min/max 后四舍五入
    assert quad_to_box([[300.4, 45.6], [10.2, 20.1], [300.1, 20.0], [10.0, 45.2]]) == [
        10,
        20,
        300,
        46,
    ]
    # 扁平 8 个数字
    assert quad_to_box([10, 20, 300, 20, 300, 45, 10, 45]) == [10, 20, 300, 45]
    # 负坐标裁到 0，避免 Java 侧出现负 px
    assert quad_to_box([[-4, -8], [20, -8], [20, 30], [-4, 30]]) == [0, 0, 20, 30]
    # 空值 / 非法输入不炸
    assert quad_to_box(None) == []
    assert quad_to_box([]) == []
    assert quad_to_box([[1, 2]]) == []


def test_quad_to_box_accepts_numpy() -> None:
    numpy = pytest.importorskip("numpy")
    assert quad_to_box(numpy.array(BOX)) == [10, 20, 300, 45]


def test_parse_rapid_output_handles_tuple_and_none() -> None:
    lines = parse_rapid_output(([[BOX, "第一行", 0.95], [BOX, "第二行", 0.5]], [0.12]))
    assert [line.text for line in lines] == ["第一行", "第二行"]
    assert lines[0].box == [10, 20, 300, 45]
    assert lines[0].confidence == 0.95
    assert lines[1].confidence == 0.5
    # 只有 (None, elapse) 时返回空列表而不是抛异常
    assert parse_rapid_output((None, [])) == []
    assert parse_rapid_output(None) == []


def test_parse_rapid_output_clamps_confidence() -> None:
    lines = parse_rapid_output([[BOX, "行", 1.7]])
    assert lines[0].confidence == 1.0


def test_parse_paddle_output_nested() -> None:
    nested = [[[BOX, ("第一行", 0.88)]]]
    lines = parse_paddle_output(nested)
    assert [line.text for line in lines] == ["第一行"]
    assert lines[0].box == [10, 20, 300, 45]
    assert lines[0].confidence == 0.88
    # 新版本 dict 形态
    newer = [
        {
            "rec_texts": ["甲"],
            "rec_scores": [0.9],
            "rec_polys": [[[0, 0], [5, 0], [5, 5], [0, 5]]],
        }
    ]
    newer_lines = parse_paddle_output(newer)
    assert [line.text for line in newer_lines] == ["甲"]
    assert newer_lines[0].box == [0, 0, 5, 5]


def test_ocr_line_data_defaults() -> None:
    line = OcrLineData(text="x", confidence=0.5)
    assert line.box == []

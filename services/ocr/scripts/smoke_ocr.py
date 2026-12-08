"""free-ocr 端到端冒烟：把一张图 POST 给 /ocr，校验契约与关键词命中。

只用标准库（urllib），不引入 requests；既能在本机跑，也能在 CI 里对着容器跑。

用法：
    python services/ocr/scripts/smoke_ocr.py                 # 用内置中文样例
    python services/ocr/scripts/smoke_ocr.py --image a.png
    python services/ocr/scripts/smoke_ocr.py --url http://127.0.0.1:8086 --expect 合约电量

退出码：0 通过；1 校验失败；2 连不上服务 / 服务未就绪。
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_EXPECT = ["合约电量", "验收标准"]


def http_json(method: str, url: str, payload: dict | None = None,
              token: str | None = None, timeout: float = 120.0) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-Internal-Token"] = token
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body) if body else {}
        except ValueError:
            parsed = {"raw": body}
        return exc.code, parsed


def main() -> int:
    parser = argparse.ArgumentParser(description="free-ocr 端到端冒烟")
    parser.add_argument("--url", default="http://127.0.0.1:8086", help="free-ocr 基地址")
    parser.add_argument("--image", default="", help="待识别图片；缺省用内置中文样例")
    parser.add_argument("--token", default="", help="FREE_OCR_INTERNAL_TOKEN（如已开启鉴权）")
    parser.add_argument("--expect", nargs="*", default=DEFAULT_EXPECT,
                        help="期望出现在识别文本里的关键词")
    parser.add_argument("--min-confidence", type=float, default=0.5)
    args = parser.parse_args()

    base = args.url.rstrip("/")

    # 1. /health 必须就绪；未就绪直接退出 2，避免误判成识别问题
    status, health = http_json("GET", f"{base}/health", timeout=10)
    print(f"[health] {status} {json.dumps(health, ensure_ascii=False)}")
    if status != 200 or not health.get("warmed"):
        print("服务未就绪：先确认模型加载完成（/health 返回 warmed=true）", file=sys.stderr)
        return 2

    # 2. 准备图片
    if args.image:
        image_path = Path(args.image)
    else:
        image_path = Path(__file__).resolve().parent / "_sample.png"
        if not image_path.is_file():
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from make_sample import SAMPLE_LINES, build, degrade, find_font

            font_path = find_font()
            image = build(SAMPLE_LINES, font_path, 34, 48)
            image = degrade(image, -0.6, 0.6)
            image.save(image_path, "PNG")
            print(f"[sample] generated {image_path}")
    if not image_path.is_file():
        print(f"图片不存在: {image_path}", file=sys.stderr)
        return 2

    raw = image_path.read_bytes()
    # suffix 带点：键必须写成 ".jpg"/".jpeg"，否则永远匹配不到。
    fmt = {".jpg": "jpeg", ".jpeg": "jpeg"}.get(
        image_path.suffix.lower(), image_path.suffix.lower().lstrip(".")
    )
    fmt = fmt if fmt in {"png", "jpeg", "bmp", "tiff"} else "png"

    # 3. 识别
    started = time.time()
    status, result = http_json("POST", f"{base}/ocr", {
        "image": base64.b64encode(raw).decode("ascii"),
        "format": fmt,
        "lang": "ch",
        "return_bbox": True,
    }, token=args.token or None)
    elapsed = time.time() - started
    print(f"[ocr] http={status} wall={elapsed:.2f}s")
    if status != 200:
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    text = result.get("text", "")
    lines = result.get("lines", [])
    confidence = float(result.get("confidence", 0) or 0)
    print(f"[ocr] engine={result.get('engine')} model={result.get('model')} "
          f"lines={len(lines)} confidence={confidence:.3f} durationMs={result.get('durationMs')}")
    print("--- text ---")
    print(text)
    print("-----------")

    failures: list[str] = []
    if not text.strip():
        failures.append("text 为空")
    if lines and "box" not in lines[0]:
        failures.append("lines[].box 缺失")
    if lines and lines[0]["box"] and len(lines[0]["box"]) != 4:
        failures.append("lines[].box 不是 [x1,y1,x2,y2]")
    if confidence < args.min_confidence:
        failures.append(f"confidence {confidence:.3f} < {args.min_confidence}")
    for keyword in args.expect:
        if keyword not in text:
            failures.append(f"未命中关键词: {keyword}")

    if failures:
        print("FAIL: " + "; ".join(failures), file=sys.stderr)
        return 1
    print(f"PASS（命中 {len(args.expect)} 个关键词，confidence {confidence:.3f}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

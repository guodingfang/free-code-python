"""生成一张「扫描件风格」的中文样例图，用于 free-ocr 的端到端冒烟。

不依赖网络、不依赖 OCR 引擎，只用 Pillow + 系统自带中文字体：
- 白底黑字、微软雅黑/宋体等宽渲染，再轻微旋转 + 高斯模糊，模拟扫描/拍照的退化；
- 输出 PNG（也支持 jpg），可直接 POST 给 free-ocr 的 /ocr。

用法：
    python services/ocr/scripts/make_sample.py out.png
    python services/ocr/scripts/make_sample.py out.jpg --lines 6

字体查找顺序：Windows 常见中文字体 → 环境变量 FREE_OCR_SAMPLE_FONT 指定的路径。
找不到任何中文字体时直接报错退出，不要生成一张全是方框的假图。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

# 按常见程度排序；任选其一存在即可
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",      # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simsun.ttc",    # 宋体
    r"C:\Windows\Fonts\simhei.ttf",    # 黑体
    r"C:\Windows\Fonts\Deng.ttf",      # 等线
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
]

SAMPLE_LINES = [
    "需求说明书 v1.2",
    "一、指标定义",
    "合约电量：指当月已签约的上网电量，单位为 MWh。",
    "结算电价：按月度加权平均计算，保留两位小数。",
    "二、验收标准",
    "1. 页面加载时间不超过 2 秒；",
    "2. 指标口径变更需在 24 小时内同步到知识库。",
    "三、备注",
    "本文件为扫描件，仅用于内部评审。",
]


def find_font() -> str:
    override = os.getenv("FREE_OCR_SAMPLE_FONT", "").strip()
    if override:
        if Path(override).is_file():
            return override
        raise SystemExit(f"FREE_OCR_SAMPLE_FONT 指向的文件不存在: {override}")
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    raise SystemExit(
        "没有找到可用的中文字体；请用 FREE_OCR_SAMPLE_FONT 指定一个 .ttf/.ttc 路径"
    )


def build(lines: list[str], font_path: str, size: int, padding: int) -> Image.Image:
    font = ImageFont.truetype(font_path, size)
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1), "white"))
    widths = [probe.textbbox((0, 0), text, font=font)[2] for text in lines]
    line_height = int(size * 1.6)
    width = max(widths) + padding * 2
    height = line_height * len(lines) + padding * 2

    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    y = padding
    for text in lines:
        draw.text((padding, y), text, font=font, fill=(25, 25, 25))
        y += line_height
    return image


def degrade(image: Image.Image, rotate: float, blur: float) -> Image.Image:
    """轻微旋转 + 模糊 + 噪声，模拟扫描退化（但不能退化到不可读）。"""
    rotated = image.rotate(rotate, expand=True, fillcolor="white")
    softened = rotated.filter(ImageFilter.GaussianBlur(radius=blur))
    # 叠加极淡的灰点，模拟纸张噪点
    noise = Image.new("RGB", softened.size, "white")
    pixels = noise.load()
    assert pixels is not None
    step = 7
    for y in range(0, softened.size[1], step):
        for x in range(0, softened.size[0], step):
            pixels[x, y] = (238, 238, 238)
    return Image.blend(softened, noise, alpha=0.25)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 free-ocr 冒烟用中文样例图")
    parser.add_argument("output", help="输出文件（.png / .jpg）")
    parser.add_argument("--lines", type=int, default=len(SAMPLE_LINES),
                        help="取前 N 行内置样例（默认全部）")
    parser.add_argument("--font-size", type=int, default=34)
    parser.add_argument("--padding", type=int, default=48)
    parser.add_argument("--rotate", type=float, default=-0.6, help="旋转角度，0 表示不旋转")
    parser.add_argument("--blur", type=float, default=0.6)
    args = parser.parse_args()

    font_path = find_font()
    lines = SAMPLE_LINES[: max(1, min(args.lines, len(SAMPLE_LINES)))]
    image = build(lines, font_path, args.font_size, args.padding)
    if args.rotate or args.blur:
        image = degrade(image, args.rotate, args.blur)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    fmt = "JPEG" if out.suffix.lower() in {".jpg", ".jpeg"} else "PNG"
    image.save(out, fmt, quality=92) if fmt == "JPEG" else image.save(out, fmt)
    print(f"wrote {out} ({image.size[0]}x{image.size[1]}, font={font_path})")
    print("expected keywords:", "、".join(lines[:3]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

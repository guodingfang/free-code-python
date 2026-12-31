# syntax=docker/dockerfile:1
#
# free-ocr 独立镜像。
#
# 构建上下文必须是**仓库根**（free-agent/），不是 services/ocr：
# 镜像需要 services/ocr/src，而根目录的 app/ 属于 free-agent 服务，两者不能混用。
#
#   docker build -f docker/ocr.Dockerfile -t free-ocr:0.1.0 .
#
# 内网环境把 python:3.12-slim 换成内网镜像源；生产建议 pin digest：
#   FROM registry.internal.example.com/library/python:3.12-slim@sha256:<digest>
FROM python:3.12-slim

# PyPI 源/超时可通过 build-arg 覆盖（测试环境走清华源，避免 files.pythonhosted.org 超时）
ARG PIP_INDEX_URL=https://pypi.org/simple

# PYTHONDONTWRITEBYTECODE：镜像里不留 .pyc；PYTHONUNBUFFERED：日志（含 /health）即时可见。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_DEFAULT_TIMEOUT=120 \
    FREE_OCR_APP_PORT=8086 \
    FREE_OCR_MODEL_DIR=/models

WORKDIR /app

# 非 root 运行：本服务要解析不可信图片，进程权限越小越好。
RUN groupadd --system --gid 10001 ocr \
    && useradd --system --uid 10001 --gid ocr --no-create-home --home-dir /app ocr \
    && mkdir -p /models \
    && chown -R ocr:ocr /app /models

# 先拷贝清单、再拷贝源码：改代码时依赖层仍可复用缓存。
COPY services/ocr/pyproject.toml services/ocr/README.md /app/services/ocr/
COPY services/ocr/src /app/services/ocr/src

# 构建上下文是仓库根，所以安装路径必须带 services/ocr 前缀。
# 只装 rapidocr 这一个可选组；需要 paddleocr 时把 [rapidocr] 换成 [paddle]。
RUN pip install --no-cache-dir -e "/app/services/ocr[rapidocr]"

# rapidocr 依赖 opencv-python，slim 镜像缺少它运行时需要的系统库（libGL / libglib / libxcb）
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libxcb1 \
    && rm -rf /var/lib/apt/lists/*

USER ocr

EXPOSE 8086

# slim 镜像里没有 curl，用标准库打 /health：
# 200 -> 健康；503（模型加载中/失败）时 urlopen 抛 HTTPError -> 非 0 退出 -> unhealthy。
# start-period 给模型首次加载留时间，不要因为冷启动把容器判死。
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8086/health', timeout=4).status == 200 else 1)"]

# `free-ocr`（pyproject [project.scripts]）读 FREE_OCR_APP_PORT，端口只在上面的 ENV 里定义一次。
CMD ["free-ocr"]

# free-agent 镜像（构建上下文 = 仓库根 free-code-python/）。
#
#   docker build -f docker/agent.Dockerfile -t free-code-python/agent .
#
# 基础镜像：内网环境请换成可用的 registry，并建议 pin digest
# （python:3.12-slim 直连 docker.io 在部分内网会 403）。
FROM python:3.12-slim

WORKDIR /app

# PyPI 源/超时可通过 build-arg 覆盖（测试环境走清华源，避免 files.pythonhosted.org 超时）
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_DEFAULT_TIMEOUT=120

# 只装本服务：packages/common 目前为空，用不到就先不依赖；
# 需要时补 COPY packages/shared ./packages/shared。
COPY services/agent/pyproject.toml services/agent/README.md /app/services/agent/
COPY services/agent/src /app/services/agent/src

RUN pip install --no-cache-dir /app/services/agent

ENV FREE_AGENT_APP_PORT=8085

EXPOSE 8085

# `free-agent` (services/agent/pyproject.toml [project.scripts]) reads FREE_AGENT_APP_PORT,
# so the port is defined once in the environment above instead of hard-coded in CMD.
CMD ["free-agent"]

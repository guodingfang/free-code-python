FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY app ./app

RUN pip install --no-cache-dir .

ENV FREE_AGENT_APP_PORT=8085

EXPOSE 8085

# `free-agent` (pyproject [project.scripts]) reads FREE_AGENT_APP_PORT, so the port is
# defined once in the environment above instead of being hard-coded in this CMD.
CMD ["free-agent"]

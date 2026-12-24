"""Agent 运行过程中的轻量进度通道。

Agent 的 generate_page / modify_page / repair_page 在 free-ai 上是 SSE 流式返回，
但 Agent 本身只取最后的 done 结果，所以用户会在 20s 规划 + 80s 生成期间看不到任何输出。
这里提供一个与当前 run 绑定的进度回调：

- 只在 ``/api/agent/stream`` 的 SSE 任务里设置 sink（ContextVar，并发 run 互不影响）；
- 没有 sink 时（非流式 run、单测）``emit_progress`` 是 no-op；
- 回调失败不影响生成逻辑 —— 进度只是观感增强，绝不能因为推一条进度而失败；
- 进度**不落库**，不进入 AgentRun.steps，避免把运行记录变得臃肿。
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

ProgressSink = Callable[[dict[str, Any]], None]

_SINK: ContextVar[ProgressSink | None] = ContextVar(
    "free_agent_progress_sink", default=None
)


@contextmanager
def progress_scope(sink: ProgressSink) -> Iterator[None]:
    """把当前异步上下文绑定到某个进度回调上；退出时恢复原值。"""
    token = _SINK.set(sink)
    try:
        yield
    finally:
        _SINK.reset(token)


def emit_progress(event: dict[str, Any]) -> None:
    """向当前 run 的进度回调发一条事件；没有绑定时静默忽略。"""
    sink = _SINK.get()
    if sink is None:
        return
    try:
        sink(event)
    except Exception:  # noqa: BLE001, S110 - 进度是增强信息，不能打断生成
        pass

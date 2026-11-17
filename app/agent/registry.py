import asyncio


class RunRegistry:
    """Tracks active SSE AgentRun tasks so they can be cancelled."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def register(self, run_id: str, task: asyncio.Task[None]) -> None:
        self._tasks[run_id] = task

    def unregister(self, run_id: str) -> None:
        self._tasks.pop(run_id, None)

    def cancel(self, run_id: str) -> asyncio.Task[None] | None:
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            return task
        return None

    def is_active(self, run_id: str) -> bool:
        task = self._tasks.get(run_id)
        return task is not None and not task.done()


run_registry = RunRegistry()

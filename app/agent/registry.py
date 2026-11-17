import asyncio


class RunRegistry:
    """Tracks active SSE AgentRun tasks so they can be cancelled."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancelled: set[str] = set()

    def register(self, run_id: str, task: asyncio.Task[None]) -> None:
        self._tasks[run_id] = task
        self._cancelled.discard(run_id)

    def unregister(self, run_id: str) -> None:
        self._tasks.pop(run_id, None)
        self._cancelled.discard(run_id)

    def cancel(self, run_id: str) -> asyncio.Task[None] | None:
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            self._cancelled.add(run_id)
            task.cancel()
            return task
        return None

    def is_active(self, run_id: str) -> bool:
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    def was_cancelled(self, run_id: str) -> bool:
        """True when the run was stopped through the cancel API.

        Client disconnect also lands in CancelledError, so this flag is the only
        way to tell the two apart for the user-facing error message.
        """
        return run_id in self._cancelled


run_registry = RunRegistry()

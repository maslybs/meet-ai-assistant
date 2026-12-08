"""Stop only the expiring assistant job, never other users or their rooms."""
import asyncio
import time


class AccessDeadline:
    def __init__(self, deadline, shutdown, *, clock=time.time, sleep=asyncio.sleep):
        self.deadline = deadline
        self.shutdown = shutdown
        self.clock = clock
        self.sleep = sleep
        self.task = asyncio.create_task(self._wait()) if deadline is not None else None

    async def _wait(self):
        while True:
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                self.shutdown(reason="Demonstration access expired")
                return
            await self.sleep(min(remaining, 30))

    async def aclose(self):
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

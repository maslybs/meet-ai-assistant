"""Small room signal for the caller's local, quiet tool-working cue."""
import asyncio
import json
import logging

_LOGGER = logging.getLogger("voice-agent.activity")


class ToolActivity:
    def __init__(self, room):
        self.room = room
        self.pending = 0
        self.sequence = 0
        self.lock = asyncio.Lock()

    async def begin(self):
        async with self.lock:
            self.pending += 1
            if self.pending == 1:
                await self._publish(True)

    async def end(self):
        async with self.lock:
            self.pending = max(0, self.pending - 1)
            if not self.pending:
                await self._publish(False)

    async def _publish(self, busy):
        self.sequence += 1
        try:
            await asyncio.wait_for(self.room.local_participant.publish_data(
                json.dumps(dict(source="voice-agent", type="tools.activity", busy=busy,
                                sequence=self.sequence, lease_ms=50000)),
                reliable=True, topic="assistant-activity",
            ), timeout=1)
        except Exception:
            # A missing cue must never break a tool, including cancellation cleanup.
            _LOGGER.debug("Activity signal unavailable")

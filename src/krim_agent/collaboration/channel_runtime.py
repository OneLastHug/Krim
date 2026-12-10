"""Application-owned channel workers; construction never starts transport I/O."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

from krim_agent.channels.service import ChannelService
from krim_agent.contracts import ServiceError

logger = logging.getLogger(__name__)


class ChannelRuntime:
    def __init__(self, channels: ChannelService, *, poll_interval: float = 0.5) -> None:
        if not 0 < poll_interval <= 60:
            raise ValueError("invalid channel poll interval")
        self.channels = channels
        self.poll_interval = poll_interval
        self.tasks: tuple[asyncio.Task[None], ...] = ()
        self.closed = False
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._worker_id = "channel-" + uuid4().hex

    async def start(self) -> None:
        async with self._lock:
            if self.closed:
                raise ServiceError("closed")
            if self.tasks:
                return
            # Expired attempts that already began I/O become unknown; the
            # outbox never converts them back into a fresh automatic send.
            await self.channels.outbox.recover()
            self.tasks = tuple(
                asyncio.create_task(self._poll(direction), name=f"krim-channel-{direction}")
                for direction in ("inbox", "outbox")
            )

    async def _poll(self, direction: str) -> None:
        queue = self.channels.inbox if direction == "inbox" else self.channels.outbox
        while not self.closed:
            adapters = getattr(self.channels.outbox, "adapters", None)
            if adapters is not None and not adapters:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval)
                except TimeoutError:
                    pass
                continue
            try:
                result = await queue.run_once(self._worker_id + "-" + direction)
                if result is not None:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.last_error = (
                    error.code if isinstance(error, ServiceError) else "execution_error"
                )
                # Exception payloads may contain private transport bodies/SQL.
                logger.error(
                    "Channel %s worker failed: code=%s type=%s",
                    direction, self.last_error, type(error).__name__,
                )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval)
            except TimeoutError:
                pass

    async def close(self) -> None:
        async with self._lock:
            tasks = self.tasks
            if not self.closed:
                self.closed = True
                self._stop.set()
                for task in tasks:
                    task.cancel()
        # Outbox.send handles cancellation by durably recording unknown after
        # I/O began. Keep the borrowed store open until that settlement finishes.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

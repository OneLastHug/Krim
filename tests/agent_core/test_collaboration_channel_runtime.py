"""Worker lifecycle recovery, retry and cancellation use the existing queues."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from krim_agent.collaboration.channel_runtime import ChannelRuntime
from krim_agent.contracts import ServiceError


class Queue:
    def __init__(self):
        self.calls = 0
        self.entered = asyncio.Event()
        self.stopped = asyncio.Event()
        self.block = asyncio.Event()
        self.failure = None

    async def run_once(self, worker_id):
        self.calls += 1
        self.entered.set()
        if self.failure is not None:
            error, self.failure = self.failure, None
            raise error
        try:
            await self.block.wait()
        finally:
            self.stopped.set()
        return None

    async def recover(self):
        self.calls += 1


def runtime():
    inbox, outbox = Queue(), Queue()
    return ChannelRuntime(SimpleNamespace(inbox=inbox, outbox=outbox), poll_interval=0.001)


async def test_start_is_idempotent_and_close_awaits_both_workers():
    value = runtime()
    await asyncio.gather(value.start(), value.start())
    tasks = value.tasks
    await asyncio.wait_for(value.channels.inbox.entered.wait(), 1)
    await asyncio.wait_for(value.channels.outbox.entered.wait(), 1)
    assert len(tasks) == 2 and value.channels.outbox.calls == 2
    await asyncio.gather(value.close(), value.close())
    assert value.closed and all(task.done() for task in tasks)
    assert value.channels.inbox.stopped.is_set() and value.channels.outbox.stopped.is_set()
    with pytest.raises(ServiceError, match="closed"):
        await value.start()


@pytest.mark.parametrize("failure,code", [
    (ServiceError("revision_conflict", 409), "revision_conflict"),
    (RuntimeError("private transport payload"), "execution_error"),
])
async def test_queue_failure_is_reported_then_worker_retries(caplog, failure, code):
    value = runtime()
    value.channels.inbox.failure = failure
    try:
        await value.start()
        await asyncio.wait_for(value.channels.outbox.entered.wait(), 1)
        for _ in range(100):
            if value.channels.inbox.calls >= 2:
                break
            await asyncio.sleep(0.001)
        assert value.channels.inbox.calls >= 2
        assert value.last_error == code
        assert "Channel inbox worker failed" in caplog.text
        assert "private transport payload" not in caplog.text
    finally:
        await value.close()


async def test_concurrent_close_does_not_cancel_a_workers_durable_cleanup_twice():
    value = runtime()
    cleaning, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def settle_on_cancel(worker_id):
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()

    value.channels.outbox.run_once = settle_on_cancel
    await value.start()
    await asyncio.wait_for(value.channels.inbox.entered.wait(), 1)
    first = asyncio.create_task(value.close())
    await asyncio.wait_for(cleaning.wait(), 1)
    second = asyncio.create_task(value.close())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert finished.is_set()


async def test_close_before_start_does_not_touch_queues():
    value = runtime()
    await value.close()
    assert value.tasks == () and value.channels.outbox.calls == value.channels.inbox.calls == 0

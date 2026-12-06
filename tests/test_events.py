"""Unit tests for EventBus priority ordering, SQLite dedup, and EventGateway lifecycle."""

from __future__ import annotations

import asyncio
from pathlib import Path

from agy_bot.db import Database
from agy_bot.events import (
    BotEvent,
    EventBus,
    EventKind,
    EventPriority,
    EventSink,
    GatewayHealth,
)


class _DummyGateway:
    def __init__(self, name: str) -> None:
        self.name = name
        self.started = False
        self.stopped = False

    async def start(self, sink: EventSink) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def health(self) -> GatewayHealth:
        return GatewayHealth(name=self.name, connected=self.started and not self.stopped)


async def test_event_bus_dedup_and_priority_order(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    bus = EventBus(db)

    # Enqueue events BEFORE starting worker so priority order is deterministically observed.
    sched = BotEvent(
        event_id="sched:1",
        kind=EventKind.SCHEDULE_HEARTBEAT,
        source="scheduler",
        priority=EventPriority.SCHEDULED,
        context_key="job:hb",
    )
    email = BotEvent(
        event_id="gmail:1",
        kind=EventKind.EMAIL_RECEIVED,
        source="email_gateway",
        priority=EventPriority.REALTIME,
        context_key="email:1",
    )
    dm = BotEvent(
        event_id="slack:1",
        kind=EventKind.MESSAGE_RECEIVED,
        source="slack_gateway",
        priority=EventPriority.INTERACTIVE,
        context_key="dm:D1",
    )

    assert await bus.publish(sched) is True
    assert await bus.publish(email) is True
    assert await bus.publish(dm) is True
    # Duplicate event_id must be ignored atomically.
    assert await bus.publish(email) is False

    processed: list[str] = []
    done = asyncio.Event()

    async def handler(ev: BotEvent) -> str:
        processed.append(ev.event_id)
        if len(processed) == 3:
            done.set()
        return f"handled:{ev.event_id}"

    gw = _DummyGateway("dummy")
    bus.register_gateway(gw)
    await bus.start(handler)
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
        assert processed == ["slack:1", "gmail:1", "sched:1"]

        health = await bus.gateway_health()
        assert len(health) == 1
        assert health[0].connected is True

        # publish_and_wait returns handler result directly.
        dm2 = BotEvent(
            event_id="slack:2",
            kind=EventKind.MESSAGE_RECEIVED,
            source="slack_gateway",
            priority=EventPriority.INTERACTIVE,
            context_key="dm:D1",
        )
        res = await bus.publish_and_wait(dm2)
        assert res == "handled:slack:2"
    finally:
        await bus.stop()
        assert gw.stopped is True


async def test_event_bus_concurrent_across_contexts_and_fifo_within_context(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    bus = EventBus(db)

    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    order: list[str] = []

    async def handler(ev: BotEvent) -> str:
        if ev.event_id == "sched:slow":
            slow_started.set()
            await release_slow.wait()
            order.append("sched:slow")
            return "slow"
        order.append(ev.event_id)
        return ev.event_id

    await bus.start(handler)
    try:
        # Start a slow background scheduled job on context "job:hb".
        await bus.publish(
            BotEvent(
                event_id="sched:slow",
                kind=EventKind.SCHEDULE_HEARTBEAT,
                source="scheduler",
                priority=EventPriority.SCHEDULED,
                context_key="job:hb",
            )
        )
        await asyncio.wait_for(slow_started.wait(), timeout=2.0)

        # Interactive DM on a different context MUST finish immediately while job:hb is blocked!
        dm_res = await asyncio.wait_for(
            bus.publish_and_wait(
                BotEvent(
                    event_id="slack:fast",
                    kind=EventKind.MESSAGE_RECEIVED,
                    source="slack",
                    priority=EventPriority.INTERACTIVE,
                    context_key="dm:D1",
                )
            ),
            timeout=1.0,
        )
        assert dm_res == "slack:fast"
        assert order == ["slack:fast"]

        # Release slow job and verify queue.join() waits for everything cleanly.
        release_slow.set()
        await asyncio.wait_for(bus._queue.join(), timeout=2.0)
        assert order == ["slack:fast", "sched:slow"]
    finally:
        await bus.stop()

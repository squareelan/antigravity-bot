"""Unified EventGateway protocol, typed BotEvent envelope, and durable priority EventBus."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agy_bot.db import Database

logger = logging.getLogger("agy_bot.events")


class EventKind(StrEnum):
    SCHEDULE_HEARTBEAT = "schedule.heartbeat"
    SCHEDULE_CRON = "schedule.cron"
    SCHEDULE_MAINTENANCE = "schedule.maintenance"
    SCHEDULE_CONSOLIDATION = "schedule.consolidation"
    MESSAGE_RECEIVED = "message.received"
    INTERACTION_RECEIVED = "interaction.received"
    EMAIL_RECEIVED = "email.received"


class EventPriority(IntEnum):
    INTERACTIVE = 0
    REALTIME = 1
    SCHEDULED = 2
    MAINTENANCE = 3


class ReplyTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = ""
    thread_ts: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class BotEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1)
    kind: EventKind
    source: str = Field(min_length=1)
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    priority: EventPriority = EventPriority.REALTIME
    context_key: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    reply_target: ReplyTarget | None = None
    is_unattended: bool = False


class GatewayHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    connected: bool
    detail: str = ""
    last_event_at: str | None = None


class EventSink(Protocol):
    async def publish(self, event: BotEvent) -> bool: ...


class EventGateway(Protocol):
    name: str

    async def start(self, sink: EventSink) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> GatewayHealth: ...


EventHandler = Callable[[BotEvent], Awaitable[Any]]


class EventBus:
    """Durable SQLite-deduplicated priority dispatcher for all scheduled & external events."""

    def __init__(self, db: Database, *, max_queue_size: int = 256) -> None:
        self.db = db
        self._queue: asyncio.PriorityQueue[
            tuple[int, int, BotEvent | None, asyncio.Future[Any] | None]
        ] = asyncio.PriorityQueue(maxsize=max_queue_size)
        self._seq = 0
        self._gateways: list[EventGateway] = []
        self._worker_task: asyncio.Task[None] | None = None
        self._in_flight_tasks: set[asyncio.Task[None]] = set()
        self._context_locks: dict[str, asyncio.Lock] = {}
        self._handler: EventHandler | None = None
        self._running = False

    def register_gateway(self, gateway: EventGateway) -> None:
        self._gateways.append(gateway)

    @property
    def gateways(self) -> list[EventGateway]:
        return list(self._gateways)

    async def publish(self, event: BotEvent) -> bool:
        """Atomically dedup and enqueue an event. Returns False if already seen."""
        inserted = await self.db.record_event_if_new(
            event_id=event.event_id,
            kind=event.kind.value,
            source=event.source,
            occurred_at=event.occurred_at.isoformat(),
            status="queued",
        )
        if not inserted:
            logger.debug("Duplicate event ignored: %s", event.event_id)
            return False
        self._seq += 1
        await self._queue.put((int(event.priority), self._seq, event, None))
        return True

    async def publish_and_wait(self, event: BotEvent) -> Any:
        """Enqueue an event and await its handler result (returns None if duplicate)."""
        inserted = await self.db.record_event_if_new(
            event_id=event.event_id,
            kind=event.kind.value,
            source=event.source,
            occurred_at=event.occurred_at.isoformat(),
            status="queued",
        )
        if not inserted:
            return None
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._seq += 1
        await self._queue.put((int(event.priority), self._seq, event, fut))
        return await fut

    async def start(self, handler: EventHandler) -> None:
        if self._running:
            return
        self._handler = handler
        self._running = True
        self._worker_task = asyncio.create_task(self._dispatch_loop(), name="event-bus-worker")
        for gateway in self._gateways:
            await gateway.start(self)

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        for gateway in reversed(self._gateways):
            with contextlib.suppress(Exception):
                await gateway.stop()
        self._seq += 1
        await self._queue.put((999, self._seq, None, None))
        if self._worker_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        if self._in_flight_tasks:
            for task in list(self._in_flight_tasks):
                task.cancel()
            await asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True)
            self._in_flight_tasks.clear()

    async def gateway_health(self) -> list[GatewayHealth]:
        results: list[GatewayHealth] = []
        for gateway in self._gateways:
            try:
                results.append(await gateway.health())
            except Exception as exc:
                results.append(
                    GatewayHealth(name=gateway.name, connected=False, detail=f"error: {exc}")
                )
        return results

    async def _dispatch_loop(self) -> None:
        assert self._handler is not None
        while True:
            _, _, event, fut = await self._queue.get()
            if event is None:
                self._queue.task_done()
                break
            task = asyncio.create_task(
                self._run_event(event, fut),
                name=f"event:{event.event_id}",
            )
            self._in_flight_tasks.add(task)
            task.add_done_callback(self._in_flight_tasks.discard)

    async def _run_event(
        self,
        event: BotEvent,
        fut: asyncio.Future[Any] | None,
    ) -> None:
        assert self._handler is not None
        lock = self._context_locks.setdefault(event.context_key, asyncio.Lock())
        try:
            async with lock:
                result = await self._handler(event)
                await self.db.update_event_status(event.event_id, "done")
                if fut is not None and not fut.done():
                    fut.set_result(result)
        except asyncio.CancelledError:
            if fut is not None and not fut.done():
                fut.cancel()
            raise
        except Exception as exc:
            logger.exception("Event handler failed for %s (%s)", event.event_id, event.kind)
            await self.db.update_event_status(
                event.event_id, "error", summary=str(exc)[:300]
            )
            if fut is not None and not fut.done():
                fut.set_exception(exc)
        finally:
            self._queue.task_done()

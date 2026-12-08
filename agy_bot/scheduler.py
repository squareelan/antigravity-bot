"""ScheduledEventGateway: heartbeats, cron jobs, quiet hours & sleep/wake misfire guard (T17)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from croniter import croniter

from agy_bot.config import QuietHoursConfig, SchedulesConfig
from agy_bot.db import Database
from agy_bot.events import BotEvent, EventKind, EventPriority, EventSink, GatewayHealth

logger = logging.getLogger("agy_bot.scheduler")

_CURSOR_HEARTBEAT = "scheduler:heartbeat"
_CURSOR_MAINTENANCE = "scheduler:maintenance"


def _hhmm_to_minutes(value: str) -> int:
    hh, mm = value.split(":", 1)
    return int(hh) * 60 + int(mm)


def is_in_quiet_hours(now: datetime, quiet: QuietHoursConfig) -> bool:
    """Return True if local time `now` falls inside quiet_hours (supports midnight wraparound)."""
    start_m = _hhmm_to_minutes(quiet.start)
    end_m = _hhmm_to_minutes(quiet.end)
    if start_m == end_m:
        return False
    cur_m = now.hour * 60 + now.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    # Midnight wraparound (e.g. 22:00 -> 08:00).
    return cur_m >= start_m or cur_m < end_m


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


class ScheduledEventGateway:
    """Emits heartbeat, cron, and maintenance BotEvents with sleep/wake misfire safety."""

    name = "scheduler"

    def __init__(
        self,
        *,
        config: SchedulesConfig,
        db: Database,
        workspace_dir: Path,
        is_paused: Callable[[], bool] = lambda: False,
        now_fn: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        poll_interval_sec: float = 30.0,
    ) -> None:
        self.config = config
        self.db = db
        self.workspace_dir = workspace_dir.resolve()
        self._is_paused = is_paused
        self._now = now_fn
        self.poll_interval_sec = poll_interval_sec

        self._sink: EventSink | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._in_flight: set[str] = set()
        self._last_event_at: str | None = None
        self._running = False

    def mark_job_finished(self, job_id: str) -> None:
        """Release the overlap guard once a scheduled event completes."""
        self._in_flight.discard(job_id)

    def _build_heartbeat_prompt(self) -> str:
        hb_path = self.workspace_dir / "HEARTBEAT.md"
        checklist = (
            hb_path.read_text(encoding="utf-8", errors="replace").strip()
            if hb_path.exists()
            else "Check for any urgent items needing attention."
        )
        return (
            "Periodic proactive heartbeat check. Review the checklist below.\n"
            "If nothing requires my attention right now, reply strictly with `HEARTBEAT_OK`.\n"
            "Otherwise, provide a brief, scannable Slack update.\n\n"
            f"{checklist}"
        )

    async def trigger_heartbeat_now(self, *, manual: bool = True) -> bool:
        """Emit an immediate heartbeat event (used by App Home button, !heartbeat, and CLI)."""
        if self._sink is None:
            return False
        if "heartbeat" in self._in_flight:
            logger.info("Skipping heartbeat trigger: previous heartbeat still in flight")
            return False

        now = self._now()
        slot_id = f"manual:{uuid.uuid4().hex[:8]}" if manual else now.isoformat()
        run_id = await self.db.try_start_job_run("heartbeat", slot_id)
        if run_id is None:
            return False

        self._in_flight.add("heartbeat")
        await self.db.set_cursor(_CURSOR_HEARTBEAT, now.isoformat())
        event = BotEvent(
            event_id=f"heartbeat:{slot_id}",
            kind=EventKind.SCHEDULE_HEARTBEAT,
            source=self.name,
            occurred_at=now.astimezone(UTC),
            priority=EventPriority.SCHEDULED,
            context_key=f"job:heartbeat:{run_id}",
            payload={
                "job_id": "heartbeat",
                "run_id": run_id,
                "prompt": self._build_heartbeat_prompt(),
                "silence_tokens": ["HEARTBEAT_OK", "NO_ACTION"],
                "manual": manual,
            },
            is_unattended=True,
        )
        self._last_event_at = datetime.now(UTC).isoformat()
        published = await self._sink.publish(event)
        if not published:
            self._in_flight.discard("heartbeat")
        return published

    async def trigger_consolidation_now(self, *, manual: bool = True) -> bool:
        """Emit an immediate daily consolidation event (manual or scheduled)."""
        if self._sink is None:
            return False
        if "consolidation" in self._in_flight:
            logger.info("Skipping consolidation trigger: previous consolidation still in flight")
            return False

        now = self._now()
        slot_id = f"manual:{uuid.uuid4().hex[:8]}" if manual else now.isoformat()
        run_id = await self.db.try_start_job_run("consolidation", slot_id)
        if run_id is None:
            return False

        self._in_flight.add("consolidation")
        event = BotEvent(
            event_id=f"consolidation:{slot_id}",
            kind=EventKind.SCHEDULE_CONSOLIDATION,
            source=self.name,
            occurred_at=now.astimezone(UTC),
            priority=EventPriority.SCHEDULED,
            context_key=f"job:consolidation:{run_id}",
            payload={
                "job_id": "consolidation",
                "run_id": run_id,
                "scheduled_for": slot_id,
                "manual": manual,
            },
            is_unattended=True,
        )
        self._last_event_at = datetime.now(UTC).isoformat()
        published = await self._sink.publish(event)
        if not published:
            self._in_flight.discard("consolidation")
        return published

    async def tick_once(self) -> list[str]:
        """Evaluate maintenance, heartbeat, and cron jobs once at current local time."""
        if self._sink is None:
            return []
        now = self._now()
        emitted: list[str] = []

        # 1. Local maintenance hook (runs even when paused or in quiet hours).
        if self.config.maintenance.enabled and "maintenance" not in self._in_flight:
            last_maint = _parse_iso_dt(await self.db.get_cursor(_CURSOR_MAINTENANCE))
            if last_maint is None:
                await self.db.set_cursor(_CURSOR_MAINTENANCE, now.isoformat())
            else:
                elapsed_min = (now - last_maint).total_seconds() / 60.0
                if elapsed_min >= self.config.maintenance.interval_minutes:
                    await self.db.set_cursor(_CURSOR_MAINTENANCE, now.isoformat())
                    self._in_flight.add("maintenance")
                    ev = BotEvent(
                        event_id=f"maintenance:{now.isoformat()}",
                        kind=EventKind.SCHEDULE_MAINTENANCE,
                        source=self.name,
                        occurred_at=now.astimezone(UTC),
                        priority=EventPriority.MAINTENANCE,
                        context_key="job:maintenance",
                        payload={"job_id": "maintenance"},
                        is_unattended=True,
                    )
                    if await self._sink.publish(ev):
                        emitted.append("maintenance")
                    else:
                        self._in_flight.discard("maintenance")

        # 2. Respect pause; check quiet hours (jobs with ignore_quiet_hours still run).
        if self._is_paused():
            return emitted
        in_quiet = is_in_quiet_hours(now, self.config.quiet_hours)

        # 3. Periodic heartbeat with sleep/wake misfire guard (suppressed in quiet hours).
        if not in_quiet and self.config.heartbeat.enabled and "heartbeat" not in self._in_flight:
            last_hb = _parse_iso_dt(await self.db.get_cursor(_CURSOR_HEARTBEAT))
            if last_hb is None:
                # First boot: initialize cursor to now so startup doesn't immediately spam.
                await self.db.set_cursor(_CURSOR_HEARTBEAT, now.isoformat())
            else:
                interval = float(self.config.heartbeat.interval_minutes)
                elapsed_min = (now - last_hb).total_seconds() / 60.0
                if elapsed_min >= interval:
                    overshoot_min = elapsed_min - interval
                    if overshoot_min <= self.config.heartbeat.misfire_grace_minutes:
                        if await self.trigger_heartbeat_now(manual=False):
                            emitted.append("heartbeat")
                    else:
                        # Mac slept past grace window: advance cursor cleanly, skip stale tick.
                        logger.info(
                            "Skipping missed heartbeat (overshoot %.1fm > grace %dm)",
                            overshoot_min,
                            self.config.heartbeat.misfire_grace_minutes,
                        )
                        await self.db.set_cursor(_CURSOR_HEARTBEAT, now.isoformat())

        # 4. Named cron jobs with UNIQUE(job_id, scheduled_for) at-most-once misfire guard.
        for job in self.config.jobs:
            if not job.enabled or job.id in self._in_flight:
                continue
            if in_quiet and not job.ignore_quiet_hours:
                continue
            prev_trigger: datetime = croniter(job.cron, now).get_prev(datetime)
            lag_min = (now - prev_trigger).total_seconds() / 60.0
            if lag_min < 0 or lag_min > job.misfire_grace_minutes:
                continue

            slot_key = prev_trigger.isoformat()
            run_id = await self.db.try_start_job_run(job.id, slot_key)
            if run_id is None:
                # Already ran (or running) for this scheduled_for slot.
                continue

            self._in_flight.add(job.id)
            ev = BotEvent(
                event_id=f"cron:{job.id}:{slot_key}",
                kind=EventKind.SCHEDULE_CRON,
                source=self.name,
                occurred_at=now.astimezone(UTC),
                priority=EventPriority.SCHEDULED,
                context_key=f"job:{job.id}:{run_id}",
                payload={
                    "job_id": job.id,
                    "run_id": run_id,
                    "scheduled_for": slot_key,
                    "prompt": job.prompt,
                    "silence_tokens": ["HEARTBEAT_OK", "NO_ACTION"],
                    "target_channel_id": job.target_channel_id,
                    "allow_network_read": job.allow_network_read,
                    "allow_aside_read": job.allow_aside_read,
                    "allowed_gsheets_write_ids": list(job.allowed_gsheets_write_ids),
                },
                is_unattended=True,
            )
            self._last_event_at = datetime.now(UTC).isoformat()
            if await self._sink.publish(ev):
                emitted.append(job.id)
            else:
                self._in_flight.discard(job.id)

        # 5. Daily adaptive consolidation job (provenance-isolated two-pass learner).
        cons = self.config.consolidation
        if not in_quiet and cons.enabled and "consolidation" not in self._in_flight:
            prev_cons: datetime = croniter(cons.cron, now).get_prev(datetime)
            lag_min = (now - prev_cons).total_seconds() / 60.0
            if 0 <= lag_min <= cons.misfire_grace_minutes:
                slot_key = prev_cons.isoformat()
                run_id = await self.db.try_start_job_run("consolidation", slot_key)
                if run_id is not None:
                    self._in_flight.add("consolidation")
                    cons_ev = BotEvent(
                        event_id=f"consolidation:{slot_key}",
                        kind=EventKind.SCHEDULE_CONSOLIDATION,
                        source=self.name,
                        occurred_at=now.astimezone(UTC),
                        priority=EventPriority.SCHEDULED,
                        context_key=f"job:consolidation:{run_id}",
                        payload={
                            "job_id": "consolidation",
                            "run_id": run_id,
                            "scheduled_for": slot_key,
                            "manual": False,
                        },
                        is_unattended=True,
                    )
                    self._last_event_at = datetime.now(UTC).isoformat()
                    if await self._sink.publish(cons_ev):
                        emitted.append("consolidation")
                    else:
                        self._in_flight.discard("consolidation")

        return emitted

    async def start(self, sink: EventSink) -> None:
        self._sink = sink
        self._stop.clear()
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="scheduled-event-gateway")
        logger.info(
            "ScheduledEventGateway started (schedule tick=%.0fs; "
            "Slack uses real-time Socket Mode WebSocket)",
            self.poll_interval_sec,
        )

    async def stop(self) -> None:
        self._running = False
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def health(self) -> GatewayHealth:
        if not self._running:
            return GatewayHealth(name=self.name, connected=False, detail="Stopped")
        if self._is_paused():
            detail = "Paused"
        elif is_in_quiet_hours(self._now(), self.config.quiet_hours):
            detail = (
                f"Quiet hours ({self.config.quiet_hours.start}–{self.config.quiet_hours.end})"
            )
        else:
            detail = f"Active ({len([j for j in self.config.jobs if j.enabled])} cron jobs)"
        return GatewayHealth(
            name=self.name,
            connected=True,
            detail=detail,
            last_event_at=self._last_event_at,
        )

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick_once()
            except Exception as exc:
                logger.exception("Scheduler tick failed: %s", exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval_sec)
                break

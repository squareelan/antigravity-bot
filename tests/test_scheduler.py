"""Unit tests for T17: ScheduledEventGateway (quiet hours, DST, misfire guard & overlap lock)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agy_bot.config import (
    CronJobConfig,
    HeartbeatConfig,
    MaintenanceConfig,
    QuietHoursConfig,
    SchedulesConfig,
)
from agy_bot.db import Database
from agy_bot.events import BotEvent
from agy_bot.scheduler import ScheduledEventGateway, is_in_quiet_hours

LA = ZoneInfo("America/Los_Angeles")


class _Sink:
    def __init__(self) -> None:
        self.events: list[BotEvent] = []

    async def publish(self, event: BotEvent) -> bool:
        self.events.append(event)
        return True


def test_quiet_hours_wraparound_and_normal_window() -> None:
    wrap = QuietHoursConfig(start="22:00", end="08:00")
    assert is_in_quiet_hours(datetime(2026, 12, 4, 23, 30, tzinfo=LA), wrap) is True
    assert is_in_quiet_hours(datetime(2026, 12, 4, 7, 59, tzinfo=LA), wrap) is True
    assert is_in_quiet_hours(datetime(2026, 12, 4, 8, 0, tzinfo=LA), wrap) is False
    assert is_in_quiet_hours(datetime(2026, 12, 4, 14, 0, tzinfo=LA), wrap) is False

    same_day = QuietHoursConfig(start="13:00", end="14:00")
    assert is_in_quiet_hours(datetime(2026, 12, 4, 13, 30, tzinfo=LA), same_day) is True
    assert is_in_quiet_hours(datetime(2026, 12, 4, 14, 1, tzinfo=LA), same_day) is False


async def test_heartbeat_interval_misfire_skip_and_overlap_guard(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    sink = _Sink()
    clock = [datetime(2026, 12, 4, 9, 0, tzinfo=LA)]

    cfg = SchedulesConfig(
        quiet_hours=QuietHoursConfig(start="22:00", end="08:00"),
        heartbeat=HeartbeatConfig(enabled=True, interval_minutes=30, misfire_grace_minutes=10),
        maintenance=MaintenanceConfig(enabled=False),
        jobs=[],
    )
    gw = ScheduledEventGateway(
        config=cfg, db=db, workspace_dir=tmp_path / "workspace", now_fn=lambda: clock[0]
    )
    gw._sink = sink

    # First tick initializes watermark without firing immediately.
    assert await gw.tick_once() == []

    # +32 min (within 10m misfire grace) -> fires heartbeat.
    clock[0] += timedelta(minutes=32)
    assert await gw.tick_once() == ["heartbeat"]
    assert len(sink.events) == 1

    # Overlap guard: while in-flight, another tick +31 min later must NOT double-fire.
    clock[0] += timedelta(minutes=31)
    assert await gw.tick_once() == []

    gw.mark_job_finished("heartbeat")

    # Simulate Mac sleeping 4 hours (overshoot >> 10m grace) -> skips stale heartbeat cleanly.
    clock[0] += timedelta(hours=4)
    assert await gw.tick_once() == []
    assert len(sink.events) == 1


async def test_cron_misfire_catchup_at_most_once_across_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    sink = _Sink()

    cfg = SchedulesConfig(
        quiet_hours=QuietHoursConfig(start="22:00", end="08:00"),
        heartbeat=HeartbeatConfig(enabled=False),
        maintenance=MaintenanceConfig(enabled=True, interval_minutes=60),
        jobs=[
            CronJobConfig(
                id="morning_briefing",
                enabled=True,
                cron="30 8 * * 1-5",  # Friday Dec 4 2026 08:30
                misfire_grace_minutes=120,
                prompt="Brief me",
            )
        ],
    )

    # Laptop wakes up at 09:45 (75m after 08:30 -> within 120m grace!) -> fires once.
    wake_time = datetime(2026, 12, 4, 9, 45, tzinfo=LA)
    gw1 = ScheduledEventGateway(
        config=cfg, db=db, workspace_dir=tmp_path / "workspace", now_fn=lambda: wake_time
    )
    gw1._sink = sink
    assert await gw1.tick_once() == ["morning_briefing"]
    assert len(sink.events) == 1

    # Simulate full bot restart at 09:50 -> UNIQUE(job_id, scheduled_for) guarantees NO duplicate!
    gw2 = ScheduledEventGateway(
        config=cfg,
        db=db,
        workspace_dir=tmp_path / "workspace",
        now_fn=lambda: wake_time + timedelta(minutes=5),
    )
    gw2._sink = sink
    assert await gw2.tick_once() == []
    assert len(sink.events) == 1

    # Maintenance runs even during quiet hours (+65m later at 23:00).
    gw3 = ScheduledEventGateway(
        config=cfg,
        db=db,
        workspace_dir=tmp_path / "workspace",
        now_fn=lambda: datetime(2026, 12, 4, 23, 0, tzinfo=LA),
    )
    gw3._sink = sink
    assert await gw3.tick_once() == ["maintenance"]


async def test_daily_consolidation_schedule_grace_overlap_and_manual_trigger(
    tmp_path: Path,
) -> None:
    from agy_bot.config import ConsolidationConfig
    from agy_bot.events import EventKind

    db = Database(tmp_path / "bot_cons.db")
    await db.initialize()
    sink = _Sink()

    cfg = SchedulesConfig(
        quiet_hours=QuietHoursConfig(start="22:00", end="08:00"),
        heartbeat=HeartbeatConfig(enabled=False),
        maintenance=MaintenanceConfig(enabled=False),
        consolidation=ConsolidationConfig(
            enabled=True, cron="0 18 * * *", misfire_grace_minutes=180
        ),
        jobs=[],
    )

    # Wakes at 19:30 (90m after 18:00 -> within 180m grace) -> emits SCHEDULE_CONSOLIDATION!
    t1 = datetime(2026, 12, 7, 19, 30, tzinfo=LA)
    gw = ScheduledEventGateway(
        config=cfg, db=db, workspace_dir=tmp_path / "workspace", now_fn=lambda: t1
    )
    gw._sink = sink
    assert await gw.tick_once() == ["consolidation"]
    assert len(sink.events) == 1
    assert sink.events[0].kind == EventKind.SCHEDULE_CONSOLIDATION
    assert sink.events[0].payload["manual"] is False

    # Overlap guard prevents duplicate while in-flight, and UNIQUE job_runs prevents duplicate
    # even after mark_job_finished for the same 18:00 slot!
    assert await gw.trigger_consolidation_now(manual=True) is False
    gw.mark_job_finished("consolidation")
    assert await gw.tick_once() == []

    # Manual trigger works cleanly once finished.
    assert await gw.trigger_consolidation_now(manual=True) is True
    assert sink.events[-1].kind == EventKind.SCHEDULE_CONSOLIDATION
    assert sink.events[-1].payload["manual"] is True


async def test_ignore_quiet_hours_job_fires_and_forwards_channel_and_grants(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bot_qh.db")
    await db.initialize()
    sink = _Sink()

    cfg = SchedulesConfig(
        quiet_hours=QuietHoursConfig(start="22:00", end="08:00"),
        heartbeat=HeartbeatConfig(enabled=True, interval_minutes=30),
        maintenance=MaintenanceConfig(enabled=False),
        jobs=[
            CronJobConfig(
                id="quiet_respecting_job",
                cron="0 6 * * 1-5",
                misfire_grace_minutes=60,
                prompt="Should wait",
            ),
            CronJobConfig(
                id="pre_market_brief",
                cron="0 6 * * 1-5",
                misfire_grace_minutes=60,
                ignore_quiet_hours=True,
                target_channel_id="C0123456789",
                allow_network_read=True,
                allow_aside_read=True,
                allowed_gsheets_write_ids=["1AbCdEfGhIjKlMnOpQrStUvWxYz"],
                prompt="Run pre-market brief",
            ),
        ],
    )

    # 06:05 AM PT on Friday Dec 4 2026 is inside quiet_hours (22:00-08:00).
    early_morning = datetime(2026, 12, 4, 6, 5, tzinfo=LA)
    gw = ScheduledEventGateway(
        config=cfg, db=db, workspace_dir=tmp_path / "workspace", now_fn=lambda: early_morning
    )
    gw._sink = sink
    emitted = await gw.tick_once()
    assert emitted == ["pre_market_brief"]
    assert len(sink.events) == 1
    payload = sink.events[0].payload
    assert payload["target_channel_id"] == "C0123456789"
    assert payload["allow_network_read"] is True
    assert payload["allow_aside_read"] is True
    assert payload["allowed_gsheets_write_ids"] == ["1AbCdEfGhIjKlMnOpQrStUvWxYz"]

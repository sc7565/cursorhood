"""The scheduler waits by the wall clock, so a sleeping computer cannot make it late."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner import scheduler  # noqa: E402


async def main() -> None:
    clock = [datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)]
    naps: list[float] = []
    slept = [timedelta()]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    async def fake_sleep(seconds: float) -> None:
        naps.append(seconds)
        # The computer sleeps for an hour during each of the first ten naps.
        extra = timedelta(hours=1) if len(naps) <= 10 else timedelta()
        slept[0] += extra
        clock[0] += timedelta(seconds=seconds) + extra

    real_datetime, real_sleep = scheduler.datetime, asyncio.sleep
    scheduler.datetime, asyncio.sleep = Clock, fake_sleep
    try:
        bot = scheduler.Scheduler.__new__(scheduler.Scheduler)
        bot._shutdown = False
        wake_at = clock[0] + timedelta(hours=15)
        await bot._sleep_until(wake_at)
    finally:
        scheduler.datetime, asyncio.sleep = real_datetime, real_sleep

    late = (clock[0] - wake_at).total_seconds()
    assert 0 <= late <= 30, f"woke {late}s late"
    assert max(naps) <= 30 and slept[0] == timedelta(hours=10)
    print("scheduler regression: ok")


asyncio.run(main())

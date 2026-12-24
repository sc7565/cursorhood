"""Work that happens between trading cycles: the daily brief and off-hours exits.

Bot schedulers sleep until the next open, so this runs as its own loop. A failure for
one bot is logged and does not stop the loop or the other bots.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from src.db.store import Store

logger = logging.getLogger(__name__)

_TICK_SECONDS = 30


def _active(store: Store, bot_id: str) -> bool:
    return (
        store.get_bot_state(bot_id, "scheduler_started") == "true"
        and store.get_bot_state(bot_id, "scheduler_paused", "false") != "true"
    )


async def _briefs() -> None:
    from runner.advisor import write_brief_if_due

    while True:
        store = Store()
        for bot in store.list_bots():
            if _active(store, bot["id"]):
                try:
                    await write_brief_if_due(bot["id"])
                except Exception as exc:
                    logger.warning("Brief check failed for bot %s: %s", bot["id"], exc)
        await asyncio.sleep(_TICK_SECONDS)


async def _exits() -> None:
    from src.setup.mcp_client import MCPClient
    from src.simulation.off_hours import CHECK_EVERY, check_exits, off_hours_session

    while True:
        if off_hours_session(datetime.now(timezone.utc)):
            store = Store()
            for bot in store.list_bots():
                # A cycle in progress may be trading the same position.
                if _active(store, bot["id"]) and not store.get_active_run(bot_id=bot["id"]):
                    try:
                        await check_exits(bot["id"], MCPClient())
                    except Exception as exc:
                        logger.warning("Off-hours check failed for bot %s: %s", bot["id"], exc)
        await asyncio.sleep(CHECK_EVERY.total_seconds())


def start() -> list[asyncio.Task[None]]:
    """Two loops, so a slow brief never holds up a stop loss."""
    return [asyncio.create_task(_briefs()), asyncio.create_task(_exits())]

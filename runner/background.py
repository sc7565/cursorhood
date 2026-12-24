"""Work that happens between trading cycles: the daily brief, fast exits, off-hours
exits and login renewal.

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


async def _fast_exits() -> None:
    from src.setup.mcp_client import MCPClient
    from src.trading.fast_exits import check_bot, is_due

    while True:
        store = Store()
        for bot in store.list_bots():
            if is_due(bot["id"]) and _active(store, bot["id"]):
                try:
                    # A slow reply for one bot must not hold up the next.
                    await asyncio.wait_for(check_bot(bot["id"], MCPClient()), timeout=45)
                except Exception as exc:
                    logger.warning("Exit check failed for bot %s: %s", bot["id"], str(exc) or type(exc).__name__)
        await asyncio.sleep(5)


async def _renew_login() -> None:
    from src.setup.renewal import renew_if_due

    while True:
        try:
            await renew_if_due()
        except Exception as exc:
            logger.warning("Login renewal check failed: %s", type(exc).__name__)
        await asyncio.sleep(300)


def start() -> list[asyncio.Task[None]]:
    """Separate loops, so a slow brief never holds up a stop loss."""
    return [asyncio.create_task(job()) for job in (_briefs, _exits, _fast_exits, _renew_login)]

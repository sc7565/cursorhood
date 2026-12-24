from __future__ import annotations

from collections import Counter
from typing import Any

from fastapi import APIRouter

from src.bots.manager import get_bot_manager
from src.db.store import Store, utc_now
from src.stats.cursor_usage import get_footer_info
from src.stats.scorecard import scorecard, todays_briefs
from src.stats.service import all_stats

router = APIRouter(prefix="/api/statistics", tags=["statistics"])


def _scheduler_bucket(sched: dict[str, Any]) -> str:
    if sched.get("running") or sched.get("running_cycle"):
        return "running_cycle"
    if not sched.get("started"):
        return "stopped"
    if sched.get("paused"):
        return "paused"
    return "active"


@router.get("/briefs")
def get_briefs() -> dict[str, Any]:
    return {"briefs": todays_briefs()}


@router.get("/scorecard")
def get_scorecard() -> dict[str, Any]:
    return scorecard()


@router.get("")
async def statistics() -> dict[str, Any]:
    store = Store()
    stats = all_stats()
    usage = store.usage_counters()
    try:
        from runner.providers.qwen_model import local_snapshot

        qwen = dict(usage.get("qwen") or {})
        qwen.update(local_snapshot())
        usage["qwen"] = qwen
    except Exception:
        usage.setdefault("qwen", {})
    footer = await get_footer_info()
    mgr = get_bot_manager()
    bots_meta = []
    scheduler_mix: Counter[str] = Counter()
    for bot in store.list_bots():
        snap = mgr.bot_snapshot(bot["id"], include_stats=False)
        sched = snap.get("scheduler") or {}
        scheduler_mix[_scheduler_bucket(sched)] += 1
        bots_meta.append(
            {
                "id": bot["id"],
                "name": bot["name"],
                "asset_class": snap.get("asset_class"),
                "simulation_mode": snap.get("simulation_mode"),
                "cursor_model": snap.get("cursor_model"),
                "model_provider": snap.get("model_provider"),
                "provider_model": snap.get("provider_model"),
                "scheduler": sched,
                "stats": stats["bots"].get(bot["id"]) or {},
            }
        )
    aggregate = {
        **stats["aggregate"],
        "scheduler": dict(scheduler_mix),
        "usage": {**usage, "cursor": footer.get("cursor") or {}},
    }
    return {"aggregate": aggregate, "bots": bots_meta, "as_of": utc_now()}

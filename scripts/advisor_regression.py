"""Daily brief, trade review and off-hours exits, on a temporary database with fakes.

Run: python scripts/advisor_regression.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db.store import Store

_TMP = tempfile.TemporaryDirectory()
_TEST_DB = Path(_TMP.name) / "bot.db"
Store.__init__.__defaults__ = (_TEST_DB,)

import src.simulation.off_hours as off
from runner import advisor
from src.settings.service import SettingsService
from src.simulation.engine import OrderIntent, save_ledger
from src.simulation.ledger import get_ledger, submit_paper_order
from src.stats.scorecard import record_trades, scorecard

FAILURES: list[str] = []
ET = ZoneInfo("America/New_York")
BOT = "advisor-stock"


def check(label: str, actual, expected) -> None:
    ok = actual == expected
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {actual!r}" + ("" if ok else f" (expected {expected!r})"))
    if not ok:
        FAILURES.append(label)


def et(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ET)


class Quotes:
    """Answers reads only."""

    def __init__(self, bid: float, ask: float, at: datetime, eligible: str = "tradable") -> None:
        self.bid, self.ask, self.at, self.eligible = bid, ask, at, eligible

    async def call_tool(self, name, args=None):
        assert not name.startswith(("place_", "cancel_")), "off-hours paper exits must not reach the broker"
        stamp = self.at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        data = {
            "get_accounts": {"accounts": [{"account_number": "T", "agentic_allowed": True}]},
            "get_equity_tradability": {"results": [{"symbol": "INTC", "tradeable": True, "all_day_tradability": self.eligible}]},
            "get_equity_quotes": {"results": [{"quote": {
                "symbol": "INTC", "bid_price": str(self.bid), "ask_price": str(self.ask),
                "venue_bid_time": stamp, "venue_ask_time": stamp,
            }}]},
        }[name]
        return {"ok": True, "result": {"data": data}}


async def main() -> int:
    store = Store()
    with store.connect() as conn:
        opened = Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve()
    if opened != _TEST_DB.resolve():
        raise SystemExit(f"Refusing to run: this would write to {opened}")
    store.create_bot(BOT, "Stocks")
    settings = SettingsService(BOT)
    settings.init_from_class("equity")
    limits, app = settings.read_limits(), settings.read_bot_app()
    limits.symbol_source, limits.allowed_symbols, limits.off_hours_exits = "static", ["INTC", "AAPL"], True
    app.daily_brief = app.trade_review = app.simulation_mode = True
    settings.write_limits(limits)
    settings.write_bot_app(app)

    # --- sessions
    for when, expected in (
        ("2026-12-28 10:00", None), ("2026-12-28 08:00", "extended"), ("2026-12-28 17:00", "extended"),
        ("2026-12-28 21:00", "overnight"), ("2026-12-29 03:00", "overnight"), ("2026-12-27 21:00", "overnight"),
        ("2026-12-26 12:00", None), ("2027-01-08 21:00", None), ("2026-12-24 14:00", "extended"),
        ("2026-12-24 18:00", None), ("2026-12-24 21:00", None), ("2026-12-25 12:00", None),
    ):
        check(f"session {when}", off.off_hours_session(et(when)), expected)

    noon = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    for stamp in ("2026-12-24T11:59:00Z", "2026-12-24T11:59:00.5Z", "2026-12-24T11:59:00.36258Z", "2026-12-24T11:59:00.123456789Z"):
        check(f"quote time {stamp[19:]}", round(off._age(stamp, noon).total_seconds()) in (59, 60), True)

    # --- off-hours exits
    save_ledger(BOT, {**get_ledger(BOT), "cash": 500.0, "settled_cash": 500.0, "seeded": True})
    run = store.create_run(bot_id=BOT, trigger="test")
    submit_paper_order(BOT, OrderIntent(symbol="INTC", side="buy", qty=1.7, reference_price=58.0, intent_key="b", run_id=run))
    night = et("2026-12-28 21:00")
    held = lambda: round(sum(p["qty"] for p in get_ledger(BOT)["positions"].values()), 2)

    check("small loss holds", await off.check_exits(BOT, Quotes(57, 57.1, night), night), [])
    check("first breach only arms", await off.check_exits(BOT, Quotes(54, 54.1, night), night), [])
    check("recovery disarms", await off.check_exits(BOT, Quotes(57, 57.1, night), night), [])
    await off.check_exits(BOT, Quotes(54, 54.1, night), night)
    check("wide spread is not trusted", await off.check_exits(BOT, Quotes(54, 56, night), night), [])
    await off.check_exits(BOT, Quotes(54, 54.1, night), night)
    check("stale quote is not trusted", await off.check_exits(BOT, Quotes(54, 54.1, night - timedelta(minutes=30)), night), [])
    check("regular hours do nothing", await off.check_exits(BOT, Quotes(40, 40.1, et("2026-12-28 11:00")), et("2026-12-28 11:00")), [])
    check("nothing sold so far", held(), 1.7)
    await off.check_exits(BOT, Quotes(54, 54.1, night), night)
    check("second breach sells", await off.check_exits(BOT, Quotes(54, 54.1, night), night), ["INTC"])
    check("only the whole share", held(), 0.7)
    check("fraction is left alone", await off.check_exits(BOT, Quotes(40, 40.1, night), night), [])
    record_trades(BOT)
    sale = next(t for t in scorecard()["trades"] if t["side"] == "sell")
    check("sale on scorecard", (sale["price"], round(sale["realized_pnl"], 2), sale["reason"].startswith("Off-hours stop loss")), (54.0, -4.0, True))

    app = settings.read_bot_app()
    app.simulation_mode = False
    settings.write_bot_app(app)
    check("live mode is refused", await off.check_exits(BOT, Quotes(40, 40.1, night), night), [])
    app.simulation_mode = True
    settings.write_bot_app(app)

    # --- advisor, with a fake model
    asked: list[str] = []
    answers: list = []

    async def fake_ask(bot_id, prompt, *, system, schema):
        asked.append(prompt)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer, "fake-model"

    async def fake_facts(symbols):
        return {"symbols": {s: {} for s in symbols}}

    async def fake_signals(symbol):
        return {}

    advisor._ask_async, advisor.gather_facts, advisor.hourly_signals = fake_ask, fake_facts, fake_signals
    check("no brief before 8:30", await advisor.write_brief_if_due(BOT, et("2026-12-28 08:00")), False)
    check("no brief on a holiday", await advisor.write_brief_if_due(BOT, et("2026-12-25 09:00")), False)
    check("nothing asked yet", len(asked), 0)
    answers[:] = [RuntimeError("down"), RuntimeError("down")]
    base = et("2026-12-28 08:30")
    for minutes in (0, 1, 16, 40):
        await advisor.write_brief_if_due(BOT, base + timedelta(minutes=minutes))
    check("failures stop after two attempts", len(asked), 2)

    today = datetime.now(timezone.utc).astimezone(ET).date().isoformat()
    answers[:] = [{"market": "Calm.", "symbols": [
        {"symbol": "INTC", "stance": "avoid", "note": "Earnings in two days."},
        {"symbol": "TSLA", "stance": "favorable", "note": "Not this bot's symbol."},
        {"symbol": "AAPL", "stance": "buy now", "note": "Unknown stance."},
    ]}]
    await advisor.write_brief(BOT)
    brief = advisor.brief_for_prompt(BOT)
    check("only valid entries kept", brief["symbols"], {"INTC": {"stance": "avoid", "note": "Earnings in two days."}})
    check("yesterday's brief is not used", advisor.read_brief(BOT, "2020-01-02"), None)
    check("brief stored for today", advisor.read_brief(BOT)["day"], today)
    from runner.prompts import build_cycle_prompt

    prompt = build_cycle_prompt(BOT, {"ok": True, "portfolio": {"data": {"cash": 1}}})
    check("brief reaches the cycle", "Earnings in two days." in prompt, True)

    answers[:] = [{"verdict": "object", "case_against": "RSI is not oversold."}]
    check("new buy reviewed", await advisor.review_new_trades(BOT), 1)
    check("not reviewed twice", await advisor.review_new_trades(BOT), 0)
    check("sells are not reviewed", sum(bool(t["review_verdict"]) for t in scorecard()["trades"]), 1)
    summary = scorecard()["summary"][0]
    check("review counted", (summary["allowed"], summary["objected"]), (0, 1))
    with store.connect() as conn:
        conn.execute("UPDATE trade_scores SET review_verdict = NULL, ts = '2026-01-02T15:00:00+00:00'")
    check("old trades are not reviewed", await advisor.review_new_trades(BOT), 0)
    check("price facts", advisor.price_facts([100.0] * 20 + [110.0])["return_5d_pct"], 10.0)

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    _TMP.cleanup()
    sys.exit(code)

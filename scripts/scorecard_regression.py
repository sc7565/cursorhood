"""Paper options and scorecard regression, on a temporary database and fake quotes.

Run: python scripts/scorecard_regression.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db.store import Store

_TMP = tempfile.TemporaryDirectory()
_TEST_DB = Path(_TMP.name) / "bot.db"
Store.__init__.__defaults__ = (_TEST_DB,)

import mcp_servers.trading.server as proxy
import src.simulation.quotes as quotes
import src.trading.historical_bars as bars
from src.settings.schema import LimitsConfig
from src.settings.service import SettingsService
from src.simulation.ledger import apply_status_log, build_simulation_overview, get_ledger, reset_ledger_for_starting_cash
from src.simulation.ledger import _positions_for_class
from src.stats.scorecard import record_trades, score_due, score_entry, scorecard

FAILURES: list[str] = []
BOT = "score-option"


def check(label: str, actual, expected) -> None:
    ok = actual == expected
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {actual!r}" + ("" if ok else f" (expected {expected!r})"))
    if not ok:
        FAILURES.append(label)


PRICES = {"bid": 0.48, "ask": 0.52, "mark": 0.50}
EXPIRY = (date.today() + timedelta(days=30)).isoformat()


class FakeClient:
    def __init__(self, token=None) -> None: ...

    async def call_tool(self, name, args=None):
        assert not name.startswith(("place_", "cancel_")), "paper mode must never reach the broker"
        if name == "get_option_instruments":
            row = {"id": "put-f", "chain_symbol": "F", "expiration_date": EXPIRY, "type": "put", "strike_price": "12.5000"}
            data = {"instruments": [row]}
        elif name == "get_option_quotes":
            quote = {"instrument_id": "put-f", "bid_price": PRICES["bid"], "ask_price": PRICES["ask"], "mark_price": PRICES["mark"]}
            data = {"results": [{"quote": quote}]}
        else:
            raise AssertionError(name)
        return {"ok": True, "result": {"data": data}}


def order(side: str, effect: str, price: str) -> dict:
    legs = [{"option_id": "put-f", "side": side, "position_effect": effect}]
    return {"legs": legs, "type": "limit", "quantity": "1", "price": price}


async def main() -> int:
    import os

    store = Store()
    with store.connect() as conn:
        opened = Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve()
    if opened != _TEST_DB.resolve():
        raise SystemExit(f"Refusing to run: this would write to {opened}")

    store.create_bot(BOT, "Options")
    settings = SettingsService(BOT)
    settings.init_from_class("option")
    settings.write_limits(LimitsConfig(
        asset_class="option", max_order_notional_usd=100, max_daily_loss_usd=50, max_open_positions=3,
        min_seconds_between_orders=60, allocated_capital_usd=300, market_hours_only=False, allowed_symbols=["F"],
        max_option_notional_usd=100, min_days_to_expiry=21, max_days_to_expiry=45,
    ))
    reset_ledger_for_starting_cash(BOT)
    from src.simulation.engine import save_ledger

    save_ledger(BOT, {**get_ledger(BOT), "cash": 300.0, "settled_cash": 300.0, "seeded": True})
    run = store.create_run(bot_id=BOT, trigger="test")
    os.environ.update(ROBINHOOD_BOT_ID=BOT, ROBINHOOD_RUN_ID=str(run), ROBINHOOD_MCP_TOKEN="fake")
    proxy.MCPClient = FakeClient

    async def fake_mark(option_id):
        return PRICES["mark"]

    quotes._fetch_option = fake_mark

    # --- paper options through the real proxy path
    result = await proxy.call_tool("place_option_order", order("buy", "open", "1.50"))
    check("paper order obeys the cost cap", getattr(result, "isError", False), True)
    await proxy.call_tool("place_option_order", order("buy", "open", "0.52"))
    held = _positions_for_class(get_ledger(BOT), "option", None)
    check("one contract held", len(held), 1)
    row = held[0] if held else {}
    check("contract terms kept", (row.get("symbol"), row.get("type"), row.get("option_id"), row.get("dte")), ("F", "put", "put-f", 30))
    check("bought at the ask", row.get("avg_cost"), 0.52)
    check("marked to market", row.get("mark"), 0.50)
    check("cash after buy", round(get_ledger(BOT)["cash"], 2), 248.0)

    store.add_event(run, "status_log", {"action": "buy", "symbols": ["F"], "reason": "Downtrend in F."})
    apply_status_log(BOT, run, {"action": "buy", "symbols": ["F"]})
    check("log entry does not buy shares", list(get_ledger(BOT)["positions"]), ["option:PUT-F"])

    PRICES.update(bid=0.80, ask=0.84, mark=0.82)
    sell_run = store.create_run(bot_id=BOT, trigger="test")
    os.environ["ROBINHOOD_RUN_ID"] = str(sell_run)
    await proxy.call_tool("place_option_order", order("sell", "close", "0.80"))
    check("position closed", get_ledger(BOT)["positions"], {})
    check("realized profit", round(get_ledger(BOT)["realized_pnl"], 2), 28.0)
    check("overview still builds", bool(build_simulation_overview(BOT)), True)

    # --- recording
    record_trades(BOT)
    record_trades(BOT)
    card = scorecard()
    check("each trade recorded once", len(card["trades"]), 2)
    entry = next(t for t in card["trades"] if t["side"] == "buy")
    check("reason kept", entry["reason"], "Downtrend in F.")
    check("put counts as bearish", entry["direction"], -1)
    summary = card["summary"][0]
    check("closed trades", (summary["closed"], summary["wins"], summary["realized_pnl"]), (1, 1, 28.0))
    check("nothing scored yet", (summary["scored"], summary["pending"], summary["enough_data"]), (0, 1, False))

    # --- scoring: Dec 24 closes early, Dec 25 is a holiday
    days = [date(2026, 12, d) for d in (22, 23, 24, 28, 29, 30, 31)] + [date(2027, 1, 4)]
    stock = dict(zip(days, (10, 10, 10, 9.9, 9.8, 9.7, 9.6, 9.5)))
    spy = dict(zip(days, (100, 100, 100, 100, 101, 101, 102, 102)))
    morning = datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)
    later = datetime(2027, 1, 10, tzinfo=timezone.utc)
    hit = score_entry(morning, -1, stock, spy, later)
    check("window skips the holiday", (hit["entry_date"], hit["exit_date"]), ("2026-12-24", "2027-01-04"))
    check("put is right when the stock lags", (hit["return_pct"], hit["spy_pct"], hit["edge_pct"]), (-5.0, 2.0, 7.0))
    after_close = datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc)
    check("after-hours decision enters next session", score_entry(after_close, 1, stock, spy, later)["entry_date"], "2026-12-24")
    check("incomplete window waits", score_entry(morning, 1, stock, spy, datetime(2027, 1, 4, 20, tzinfo=timezone.utc)), None)
    gap = {d: p for d, p in stock.items() if d != days[-1]}
    check("missing close is not guessed", score_entry(morning, 1, gap, spy, later), None)

    async def fake_bars(symbols, **_):
        def rows(series):
            return {"bars": [
                {"time": f"{d}T00:00:00Z", "open": p, "high": p, "low": p, "close": p, "volume": 1} for d, p in series.items()
            ]}
        return {"symbols": {"F": rows(stock), "SPY": rows(spy)}}

    bars.fetch_daily_bars = fake_bars
    with store.connect() as conn:
        conn.execute("UPDATE trade_scores SET ts = ? WHERE side = 'buy'", (morning.isoformat(),))
    check("settled", await score_due(BOT, now=later), 1)
    check("not settled twice", await score_due(BOT, now=later), 0)
    summary = scorecard()["summary"][0]
    check("scored summary", (summary["scored"], summary["beat_spy"], summary["avg_edge_pct"]), (1, 1, 7.0))
    from src.trading.allocation import record_order_sent

    live_run = store.create_run(bot_id=BOT, trigger="test")
    legs = [{"option_id": "put-f", "side": "buy", "position_effect": "open"}]
    record_order_sent(live_run, "place_option_order", {
        "legs": legs, "quantity": "1", "price": "0.52", "symbol": "F", "option_type": "put",
        "expiration_date": EXPIRY, "strike_price": "12.5000",
    })
    record_trades(BOT)
    live = next(t for t in scorecard()["trades"] if t["mode"] == "live")
    check("live option recorded", (live["symbol"], live["direction"], live["notional"], live["contract"]), ("F", -1, 52.0, f"{EXPIRY} $12.5 put"))
    store.delete_bot_runs(BOT)
    check("paper reset keeps live trades", [t["mode"] for t in scorecard()["trades"]], ["live"])

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    _TMP.cleanup()
    sys.exit(code)

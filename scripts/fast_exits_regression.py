"""Fast stop loss and take profit, against a fake broker and a temporary database.

Run: python scripts/fast_exits_regression.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db.store import Store

_TMP = tempfile.TemporaryDirectory()
_TEST_DB = Path(_TMP.name) / "bot.db"
Store.__init__.__defaults__ = (_TEST_DB,)

from src.settings.schema import LimitsConfig
from src.settings.service import SettingsService
from src.stats.scorecard import scorecard
from src.trading import allocation, fast_exits

logging.disable(logging.CRITICAL)
FAILURES: list[str] = []
ET = ZoneInfo("America/New_York")
TEN = datetime(2026, 12, 28, 10, 0, tzinfo=ET)
SIX = datetime(2026, 12, 28, 6, 15, tzinfo=ET)


def check(label: str, actual, expected) -> None:
    ok = actual == expected
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {actual!r}" + ("" if ok else f" (expected {expected!r})"))
    if not ok:
        FAILURES.append(label)


class Broker:
    def __init__(self, qty="1.5", cost="100", bid=100.0, ask=100.1, option=False) -> None:
        self.qty, self.cost, self.bid, self.ask, self.option = qty, cost, bid, ask, option
        self.available, self.age, self.now = None, timedelta(seconds=5), TEN
        self.reply = {"ok": True, "result": {"data": {"id": "o1", "state": "queued"}}}
        self.open_orders: list[dict] = []
        self.placed: list[dict] = []
        self.cancelled: list[str] = []
        self.hang = False

    async def call_tool(self, name, args=None):
        stamp = (self.now - self.age).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.12345Z")
        if name.startswith("place_"):
            self.placed.append(dict(args))
            if self.hang:
                await asyncio.sleep(5)
            return self.reply
        if name.startswith("cancel_"):
            self.cancelled.append(args["order_id"])
            return {"ok": True, "result": {"data": {}}}
        price = {"bid_price": str(self.bid), "ask_price": str(self.ask)}
        data = {
            "get_accounts": {"accounts": [{"account_number": "T", "agentic_allowed": True}]},
            "get_equity_positions": {"positions": [] if not self.qty else [{
                "symbol": "ACME", "quantity": self.qty, "average_buy_price": self.cost,
                "shares_available_for_sells": self.qty if self.available is None else self.available,
            }]},
            "get_option_positions": {"positions": [{"option_id": "c1", "quantity": "1", "average_price": self.cost}]},
            "get_equity_quotes": {"results": [{"quote": {"symbol": "ACME", **price, "venue_bid_time": stamp, "venue_ask_time": stamp}}]},
            "get_option_quotes": {"results": [{"quote": {
                "instrument_id": "c1", **price, "mark_price": str((self.bid + self.ask) / 2), "updated_at": stamp,
            }}]},
            "get_equity_orders": {"orders": self.open_orders},
            "get_option_orders": {"orders": self.open_orders},
            "get_option_instruments": {"instruments": [{
                "id": "c1", "chain_symbol": "ACME", "type": "call", "strike_price": "10",
                "expiration_date": (date.today() + timedelta(days=30)).isoformat(),
            }]},
        }[name]
        return {"ok": True, "result": {"data": data}}


def new_bot(bot_id: str, asset_class: str, stop: float, take: float, live: bool = True) -> None:
    Store().create_bot(bot_id, bot_id)
    settings = SettingsService(bot_id)
    settings.init_from_class(asset_class)
    settings.write_limits(LimitsConfig(
        asset_class=asset_class, max_order_notional_usd=125, max_daily_loss_usd=50, max_open_positions=5,
        min_seconds_between_orders=60, fast_exits=True, stop_loss_pct=stop, take_profit_pct=take,
        early_start_et="06:00" if asset_class == "equity" else None,
    ))
    app = settings.read_bot_app()
    app.simulation_mode = not live
    settings.write_bot_app(app)


async def ticks(bot: str, broker: Broker, count: int, start: datetime = TEN, step: int = 15) -> int:
    """Run checks `step` seconds apart. Returns how many orders were placed during them."""
    before = len(broker.placed)
    for i in range(count):
        broker.now = start + timedelta(seconds=i * step)
        await fast_exits.check_bot(bot, broker, broker.now)
    return len(broker.placed) - before


def reset() -> None:
    fast_exits._states.clear()
    fast_exits._next_check.clear()


async def main() -> int:
    with Store().connect() as conn:
        opened = Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve()
    if opened != _TEST_DB.resolve():
        raise SystemExit(f"Refusing to run: this would write to {opened}")
    new_bot("s", "equity", 5, 5)
    new_bot("o", "option", 40, 50)
    rules = allocation._rules()
    rules.is_market_hours = lambda limits=None: True

    # --- when not to sell
    check("price near cost", await ticks("s", Broker(bid=97, ask=97.1), 4), 0)
    reset()
    check("one bad print", await ticks("s", Broker(bid=90, ask=90.1), 1), 0)
    calm = Broker()
    await ticks("s", calm, 1, TEN + timedelta(seconds=15))
    calm.bid, calm.ask = 90, 90.1
    check("two bad prints that are not in a row", await ticks("s", calm, 1, TEN + timedelta(seconds=30)), 0)
    reset()
    check("wide spread", await ticks("s", Broker(bid=90, ask=95), 4), 0)
    stale = Broker(bid=90, ask=90.1)
    stale.age = timedelta(minutes=5)
    reset()
    check("old quote", await ticks("s", stale, 4), 0)
    reset()
    check("looks like a stock split", await ticks("s", Broker(bid=25, ask=25.1), 4), 0)
    reset()
    check("missing quote", await ticks("s", Broker(bid=0, ask=0), 4), 0)
    reset()
    check("market closed", await ticks("s", Broker(bid=90, ask=90.1), 4, TEN.replace(hour=17)), 0)
    check("holiday", await ticks("s", Broker(bid=90, ask=90.1), 4, datetime(2026, 12, 25, 10, tzinfo=ET)), 0)
    reset()
    check("nothing held", await ticks("s", Broker(qty="", bid=90, ask=90.1), 4), 0)

    # --- stocks
    reset()
    drop = Broker(bid=94, ask=94.1)
    check("stop loss on the second check", await ticks("s", drop, 2), 1)
    order = drop.placed[0]
    check("sells everything at market", (order["side"], order["type"], order["quantity"], order["market_hours"]), ("sell", "market", "1.5", "regular_hours"))
    check("no second order while it fills", await ticks("s", drop, 1, TEN + timedelta(seconds=30)), 0)
    check("reason on scorecard", scorecard()["trades"][0]["reason"], "Stop loss: -6.0% against cost.")
    check("not bought back today", fast_exits.sold_today("s", "ACME"), True)
    check("other symbols can be bought", fast_exits.sold_today("s", "OTHER"), False)
    reset()
    check("take profit", await ticks("s", Broker(bid=106, ask=106.1), 2), 1)
    reset()
    early = Broker(bid=94, ask=94.1)
    rules.is_market_hours = lambda limits=None: limits is not None
    await ticks("s", early, 2, SIX)
    order = early.placed[0]
    check("before 9:30", (order["type"], order["quantity"], order["limit_price"], order["market_hours"]), ("limit", "1", "94.00", "all_day_hours"))
    reset()
    check("fraction waits for the open", await ticks("s", Broker(qty="0.4", bid=94, ask=94.1), 4, SIX), 0)
    rules.is_market_hours = lambda limits=None: True

    # --- a broker that misbehaves
    reset()
    lost = Broker(bid=94, ask=94.1)
    lost.reply = {"ok": False, "error": "timeout"}
    await ticks("s", lost, 3)
    check("no reply: same order is retried", (len(lost.placed), len({o["ref_id"] for o in lost.placed})), (2, 1))
    reset()
    slow = Broker(bid=94, ask=94.1)
    slow.hang = True
    await ticks("s", slow, 1)
    try:
        await asyncio.wait_for(fast_exits.check_bot("s", slow, TEN + timedelta(seconds=15)), timeout=0.3)
    except asyncio.TimeoutError:
        pass
    slow.hang = False
    await ticks("s", slow, 1, TEN + timedelta(seconds=30))
    check("cut off mid-order: same order is retried", (len(slow.placed), len({o["ref_id"] for o in slow.placed})), (2, 1))
    reset()
    refused = Broker(bid=94, ask=94.1)
    refused.reply = {"ok": True, "result": {"error": {"message": "rejected"}}}
    check("rejections back off after three", await ticks("s", refused, 12), 3)
    reset()
    text = Broker(bid=94, ask=94.1)
    text.reply = {"ok": True, "result": "API error 400: bad order"}
    await ticks("s", text, 2)
    check("an error message is not a sale", fast_exits._states[("s", "ACME")].failures, 1)
    reset()
    busy = Broker(bid=94, ask=94.1)
    busy.available = "0"
    mine = {"id": "old", "symbol": "ACME", "side": "sell", "placed_agent": "agentic", "created_at": "2026-12-28T14:50:00Z"}
    busy.open_orders = [mine, {**mine, "id": "yours", "placed_agent": "user"}]
    check("shares in an open order", await ticks("s", busy, 2), 0)
    check("only the agent's stale order is cancelled", busy.cancelled, ["old"])

    # --- trailing stop: +5% starts following, a 2% fall from the high sells
    new_bot("t", "equity", 5, 5)
    own = SettingsService("t")
    own.write_limits(own.read_limits().model_copy(update={"trailing_stop_pct": 2.0}))
    clock = [TEN]

    async def at(broker, price, count=2) -> int:
        """`count` checks in a row at this bid, later than any before."""
        broker.bid, broker.ask = price, price + 0.1
        clock[0] += timedelta(seconds=15 * count)
        return await ticks("t", broker, count, clock[0] - timedelta(seconds=15 * (count - 1)))

    reset()
    run = Broker()
    check("reaching the gain does not sell", await at(run, 106, 4), 0)
    check("still rising", await at(run, 110, 3), 0)
    check("a small fall holds", await at(run, 108.5, 3), 0)
    check("one print below the line holds", await at(run, 107, 1), 0)
    check("and recovers", await at(run, 109, 2), 0)
    check("one spike does not raise the high", (await at(run, 130, 1), await at(run, 109, 3)), (0, 0))
    reset()  # as after a restart
    check("the high survives a restart and sells on a 2% fall", await at(run, 107.7, 3), 1)
    check("trailing sale reason", scorecard()["trades"][0]["reason"], "Trailing stop: +7.7% against cost, 2.1% below the high of $110.00.")
    reset()
    Store().set_state("bot:t:trail", "{}")
    fresh = Broker()
    check("never reached the gain: a fall does not sell", (await at(fresh, 104), await at(fresh, 100, 4)), (0, 0))
    check("stop loss still applies", await at(fresh, 94, 2), 1)
    reset()
    gap = Broker()
    check("armed", await at(gap, 106), 0)
    check("a gap far below the high still sells", await at(gap, 101, 3), 1)
    reset()
    added = Broker()
    await at(added, 110)
    added.cost = "108"
    check("a new average cost starts over", await at(added, 107, 4), 0)
    gone = Broker(qty="")
    await at(gone, 107, 1)
    check("a closed position is forgotten", Store().get_state("bot:t:trail"), "{}")

    # --- options, with cost quoted per share or per contract
    for cost in ("0.50", "50"):
        reset()
        broker = Broker(cost=cost, bid=0.27, ask=0.29, option=True)
        await ticks("o", broker, 2)
        order = broker.placed[0] if broker.placed else {}
        check(f"option stop, cost {cost}", (order.get("price"), order.get("quantity"), (order.get("legs") or [{}])[0].get("position_effect")), ("0.27", "1", "close"))
        reset()
        check(f"option down 30%, cost {cost}", await ticks("o", Broker(cost=cost, bid=0.34, ask=0.36, option=True), 3), 0)
    reset()
    waiting = Broker(cost="0.50", bid=0.27, ask=0.29, option=True)
    waiting.open_orders = [{
        "id": "x", "placed_agent": "agentic", "created_at": "2026-12-28T14:50:00Z",
        "legs": [{"option_id": "c1", "side": "sell"}],
    }]
    check("option order already open", (await ticks("o", waiting, 2), waiting.cancelled), (0, ["x"]))
    reset()
    check("options before 9:30", await ticks("o", Broker(cost="0.50", bid=0.27, ask=0.29, option=True), 4, SIX), 0)

    # --- buying back, turning it off, paper mode
    buy = {"symbol": "ACME", "side": "buy", "type": "market", "dollar_amount": "50"}
    refusal = await allocation.check_live_order("place_equity_order", buy, client=Broker(), bot_id="s", run_id=None)
    check("spacing applies first", "between orders" in (refusal or ""), True)
    with Store().connect() as conn:
        conn.execute("DELETE FROM agent_events WHERE type = 'order_sent'")
    refusal = await allocation.check_live_order("place_equity_order", buy, client=Broker(), bot_id="s", run_id=None)
    check("gate refuses buying back", "stop loss or take profit today" in (refusal or ""), True)
    settings = SettingsService("s")
    limits = settings.read_limits()
    limits.fast_exits = False
    settings.write_limits(limits)
    reset()
    check("switched off", await ticks("s", Broker(bid=90, ask=90.1), 4), 0)

    new_bot("p", "equity", 5, 5, live=False)
    from src.simulation.engine import OrderIntent, save_ledger
    from src.simulation.ledger import get_ledger, submit_paper_order

    save_ledger("p", {**get_ledger("p"), "cash": 500.0, "settled_cash": 500.0, "seeded": True})
    submit_paper_order("p", OrderIntent(symbol="ACME", side="buy", qty=1.5, reference_price=100.0, intent_key="b"))
    paper = Broker(bid=94, ask=94.1)
    reset()
    check("paper mode sends nothing live", await ticks("p", paper, 2), 0)
    check("paper position sold", (get_ledger("p")["positions"], round(get_ledger("p")["realized_pnl"], 2)), ({}, -9.0))
    old = LimitsConfig.model_validate({**limits.model_dump(exclude={"stop_loss_pct"}), "off_hours_stop_loss_pct": 7})
    check("older setting is carried over", old.stop_loss_pct, 7.0)

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    _TMP.cleanup()
    sys.exit(code)

"""Live order gate regression: budgets, order caps, exits, and spacing.

Uses a fake broker and a temporary database, so nothing can reach Robinhood.
Run: python scripts/order_gate_regression.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db.store import Store as _Store

# Store binds its database path as a default argument, so that is what must change.
_TMP = tempfile.TemporaryDirectory()
_TEST_DB = Path(_TMP.name) / "bot.db"
_Store.__init__.__defaults__ = (_TEST_DB,)

from src.db.store import Store
from src.settings.schema import LimitsConfig
from src.settings.service import SettingsService
from src.trading.allocation import check_live_order, option_cost, record_order_sent

FAILURES: list[str] = []


def check(label: str, refusal: str | None, expected: str | None) -> None:
    """`expected` is a fragment of the refusal, or None when the order should pass."""
    ok = refusal is None if expected is None else bool(refusal) and expected.lower() in refusal.lower()
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {refusal!r}")
    if not ok:
        FAILURES.append(label)


class FakeBroker:
    """Answers the read tools the gate uses. Placing an order is an error."""

    def __init__(self, **data) -> None:
        self.data = data
        self.fail: set[str] = set()

    async def call_tool(self, name, arguments=None):
        assert not name.startswith("place_"), "the gate must never place an order"
        if name in self.fail:
            return {"ok": False, "error": "unavailable"}
        d = self.data
        body = {
            "get_accounts": {"accounts": [{"account_number": "TEST", "agentic_allowed": True}]},
            "get_portfolio": {"equity_value": d.get("equity", "0"), "options_value": d.get("options", "0")},
            "get_equity_positions": {"positions": d.get("equity_rows", [])},
            "get_option_positions": {"positions": d.get("option_rows", [])},
            "get_equity_orders": {"orders": d.get("equity_orders", [])},
            "get_option_orders": {"orders": d.get("option_orders", [])},
            "get_equity_quotes": {
                "results": [{"quote": {"symbol": "NVDA", "ask_price": "190", "last_trade_price": "189"}}]
            },
            "get_option_instruments": {
                "instruments": [
                    {"id": "c-ford", "chain_symbol": "F", "expiration_date": d.get("expiry"), "type": "call"},
                    {"id": "c-spy", "chain_symbol": "SPY", "expiration_date": d.get("expiry"), "type": "call"},
                ]
            },
        }[name]
        return {"ok": True, "result": {"data": body}}


def new_bot(bot_id: str, asset_class: str, **limits) -> int:
    store = Store()
    if store.get_bot(bot_id) is None:
        store.create_bot(bot_id, bot_id)
    settings = SettingsService(bot_id)
    settings.init_from_class(asset_class)
    settings.write_limits(LimitsConfig(asset_class=asset_class, market_hours_only=False, **limits))
    app = settings.read_bot_app()
    app.simulation_mode = False
    settings.write_bot_app(app)
    return store.create_run(bot_id=bot_id, trigger="test")


async def main() -> int:
    with Store().connect() as conn:
        opened = Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve()
    if opened != _TEST_DB.resolve():
        raise SystemExit(f"Refusing to run: this would write to {opened}")

    from datetime import date, timedelta

    expiry = (date.today() + timedelta(days=30)).isoformat()
    common = dict(max_daily_loss_usd=50, min_seconds_between_orders=60)
    stock_run = new_bot(
        "gate-stock", "equity", max_order_notional_usd=125, max_open_positions=3, allocated_capital_usd=700, **common
    )
    option_run = new_bot(
        "gate-option", "option", max_order_notional_usd=100, max_open_positions=3, allocated_capital_usd=300,
        max_option_notional_usd=100, min_days_to_expiry=21, max_days_to_expiry=45, allowed_symbols=["F"], **common
    )

    async def stock(broker, **args):
        order = {"symbol": "NVDA", "side": "buy", "type": "market", **args}
        return await check_live_order("place_equity_order", order, client=broker, bot_id="gate-stock", run_id=stock_run)

    async def option(broker, option_id="c-ford", side="buy", effect="open", **args):
        order = {
            "legs": [{"option_id": option_id, "side": side, "position_effect": effect}],
            "type": "limit", "quantity": "1", **args,
        }
        return await check_live_order("place_option_order", order, client=broker, bot_id="gate-option", run_id=option_run)

    empty = FakeBroker(expiry=expiry)
    check("equity buy inside budget", await stock(empty, dollar_amount="100"), None)
    check("equity dollar_amount over order cap", await stock(empty, dollar_amount="500"), "exceeds max")
    check("share count is priced, not read as dollars", await stock(empty, quantity="1"), "exceeds max")

    held = [{"symbol": "AMD", "quantity": "3", "average_buy_price": "210"}]
    busy = FakeBroker(expiry=expiry, equity="500", equity_rows=held)
    check("budget uses cost when value has fallen", await stock(busy, dollar_amount="100"), "over budget")
    check("buy that exactly fills the budget", await stock(busy, dollar_amount="70"), None)
    check("large exit is not blocked", await stock(busy, symbol="AMD", side="sell", quantity="3"), None)

    resting = [{"symbol": "AMD", "side": "buy", "quantity": "2", "cumulative_quantity": "0", "price": "320"}]
    check("resting buys count", await stock(FakeBroker(equity_orders=resting), dollar_amount="100"), "over budget")
    options_only = FakeBroker(expiry=expiry, options="290")
    check("option holdings do not use the stock budget", await stock(options_only, dollar_amount="100"), None)
    many = [{"symbol": s, "quantity": "1", "average_buy_price": "10"} for s in ("A", "B", "C")]
    check("max open positions", await stock(FakeBroker(equity_rows=many), dollar_amount="20"), "max open positions")

    down = FakeBroker(expiry=expiry)
    down.fail = {"get_portfolio"}
    check("unreadable account refuses a buy", await stock(down, dollar_amount="20"), "could not finish")

    check("option buy inside limits", await option(empty, price="0.52"), None)
    check("option over cost cap", await option(empty, price="1.60"), "exceeds max")
    check("option without a price", await option(empty, type="market"), "cost is unknown")
    check("underlying outside the list", await option(empty, option_id="c-spy", price="0.50"), "not in allowed list")
    check("selling premium", await option(empty, side="sell", price="0.50"), "selling options is disabled")
    near = FakeBroker(expiry=(date.today() + timedelta(days=5)).isoformat())
    check("expiry too close to open", await option(near, price="0.50"), "below the 21-day minimum")
    check("sell to close near expiry", await option(near, side="sell", effect="close", price="0.20"), None)
    rows = [{"option_id": f"x{i}", "chain_symbol": "F", "quantity": "1", "average_price": "130"} for i in range(2)]
    full = FakeBroker(expiry=expiry, options="250", option_rows=rows)
    check("option budget with per-contract cost", await option(full, price="0.60"), "over budget")

    two_legs = {"legs": [{"option_id": "c-ford", "side": "buy"}, {"option_id": "c-spy", "side": "sell"}], "quantity": "1"}
    check(
        "multi-leg order",
        await check_live_order("place_option_order", two_legs, client=empty, bot_id="gate-option", run_id=option_run),
        "single-leg",
    )
    check(
        "wrong asset class",
        await check_live_order("place_option_order", {"legs": [{"option_id": "c-ford"}]}, client=empty, bot_id="gate-stock", run_id=stock_run),
        "trades equity only",
    )

    record_order_sent(stock_run, "place_equity_order")
    check("spacing after a sent order", await stock(empty, dollar_amount="20"), "between orders")
    check("other bot is not slowed down", await option(empty, price="0.52"), None)
    check(
        "cancel is always allowed",
        await check_live_order("cancel_equity_order", {"order_id": "1"}, client=empty, bot_id="gate-stock", run_id=stock_run),
        None,
    )
    check("option cost per share", None if option_cost([{"qty": 2, "avg_cost": 0.5}], 90) == 100 else "wrong", None)
    check("option cost per contract", None if option_cost([{"qty": 2, "avg_cost": 50}], 90) == 100 else "wrong", None)

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    _TMP.cleanup()
    sys.exit(code)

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
            "get_accounts": {"accounts": [{"account_number": "TEST", "rhs_account_number": "RHS", "agentic_allowed": True}]},
            "get_realized_pnl": {"total_returns": d.get("realized", "0")},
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

    from src.trading import allocation

    rules = allocation._rules()
    real_hours = rules.is_market_hours
    rules.is_market_hours = lambda limits=None: True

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

    # --- what the model writes must not change how an order is judged
    for extra in ({"limit_price": "0.01"}, {"stop_price": "0.01"}):
        check(f"market buy with {next(iter(extra))}", await stock(empty, quantity="100", **extra), "takes no limit_price")
    check("zero dollars beside a share count", await stock(empty, quantity="100", dollar_amount=0), "not both")
    check("a size that is not a number", await stock(empty, dollar_amount="nan"), "unknown")
    hollow = {"legs": [{}], "option_id": "c-ford", "side": "buy", "position_effect": "close", "quantity": "1", "price": "20"}
    check(
        "empty leg does not borrow outer fields",
        await check_live_order("place_option_order", hollow, client=empty, bot_id="gate-option", run_id=option_run),
        "could not finish",
    )
    check("made-up notional", await stock(empty, quantity="100", notional="1"), "quantity or dollar_amount only")
    check("quantity and dollars together", await stock(empty, quantity="100", dollar_amount="1"), "not both")
    check("stop buy is not priced below the quote", await stock(empty, type="stop_market", quantity="1", stop_price="1"), "exceeds max")
    check("direction does not hide a sale", await option(empty, side="sell", price="0.50", direction="credit"), "selling options is disabled")
    check("closing is read from the leg", await option(empty, price="20", position_effect="close"), "exceeds max")
    check(
        "option without legs",
        await check_live_order("place_option_order", {"option_id": "c-ford", "side": "buy", "quantity": "1", "price": "0.5"},
                               client=empty, bot_id="gate-option", run_id=option_run),
        "single-leg",
    )
    for extra, words in (({"quantity": "1"}, "unknown"), ({"quantity": "1", "price": "0.01", "notional": "1"}, "unknown")):
        crypto = {"symbol": "BTC-USD", "side": "buy", "type": "market", **extra}
        try:
            rules.check_crypto(crypto, {"crypto_enabled": True, "allowed_crypto_pairs": ["BTC-USD"], "max_crypto_notional_usd": 100})
            got = None
        except rules.TradeDecision as decision:
            got = decision.message
        check("crypto market order without dollars", got, words)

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

    # --- daily loss, unreadable holdings, exits
    check("loss under the limit", await option(FakeBroker(expiry=expiry, realized="-49.99"), price="0.52"), None)
    losing = FakeBroker(expiry=expiry, realized="-50")
    check("daily loss stops new buys", await option(losing, price="0.52"), "daily loss limit")
    check("daily loss still allows selling", await option(losing, side="sell", effect="close", price="0.20"), None)
    blind = FakeBroker(expiry=expiry, options="120")
    check("unreadable holdings stop buying", await option(blind, price="0.52"), "could not be read")
    check("exit right after an order", await stock(busy, symbol="AMD", side="sell", quantity="3"), None)

    # --- before 9:30
    rules.is_market_hours = lambda limits=None: limits is not None
    store = Store()
    with store.connect() as conn:
        conn.execute("DELETE FROM agent_events WHERE type = 'order_sent'")
    check("early dollar order", await stock(empty, dollar_amount="100"), "whole shares")
    check("early fraction", await stock(empty, type="limit", quantity="0.5", limit_price="50"), "whole shares")
    check("early market sell", await stock(busy, symbol="AMD", side="sell", quantity="3"), "whole shares")
    check("early whole-share limit", await stock(empty, type="limit", quantity="2", limit_price="50"), None)
    rules.is_market_hours = real_hours

    from datetime import datetime, time, timezone
    from zoneinfo import ZoneInfo

    from src.setup.mcp_client import MCPClient, _current_price
    from src.trading import market_hours as mh
    from src.trading.options import enrich_option_positions
    from src.trading.scanners import scan_symbols

    def same(label, actual, expected):
        check(label, None if actual == expected else f"got {actual!r}", None)

    et = lambda text: datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("America/New_York"))
    six = mh.opening_time("06:00")
    same("early start", (six, mh.opening_time("06:00", "option"), mh.opening_time(None)), (time(6), time(9, 30), time(9, 30)))
    same("open at six", [mh.is_market_hours(et(f"2026-12-24 {t}"), opens=six) for t in ("05:59", "06:00", "12:59", "13:00")], [False, True, True, False])
    same("next start skips the holiday", mh.next_market_open(et("2026-12-24 14:00"), opens=six), et("2026-12-28 06:00"))
    same("wakes at six", mh.seconds_until_next_wake(300, True, et("2026-12-24 05:00"), opens=six), 3600.0)
    same("order sessions", [mh.order_session(et(f"2026-12-24 {t}")) for t in ("06:30", "07:30", "10:00")], ["all_day_hours", "extended_hours", "regular_hours"])
    rows = [{"ticker": t, "columns": {"RSI (14, 1H)": v}} for t, v in (("B", "37"), ("A", "21"), ("C", "30"))]
    same("scan order", scan_symbols({"data": {"result": {"results": rows}}}, limit=2), ["A", "C"])
    quote = {
        "last_trade_price": "10", "venue_last_trade_time": "2026-12-23T21:00:00Z",
        "last_non_reg_trade_price": "9", "venue_last_non_reg_trade_time": "2026-12-24T11:00:00Z",
    }
    real_open = mh.is_market_hours
    mh.is_market_hours = lambda *a, **k: False
    same("price before the open", _current_price(quote), "9")
    mh.is_market_hours = lambda *a, **k: True
    same("price in regular hours", _current_price(quote), "10")
    mh.is_market_hours = real_open

    early = {"2026-12-28 06:00": True, "2026-12-28 10:59": True, "2026-12-28 11:00": False, "2026-12-27 09:00": False}
    same("buying waits for the first hourly bar", {t: mh.before_buying_opens("11:00", et(t)) for t in early}, early)
    same("no wait unless set", mh.before_buying_opens(None, et("2026-12-28 09:31")), False)
    rules.is_market_hours = lambda limits=None: True
    real_wait, mh.before_buying_opens = mh.before_buying_opens, lambda start, *a, **k: bool(start)
    for bot in ("gate-stock", "gate-option"):
        own = SettingsService(bot)
        own.write_limits(own.read_limits().model_copy(update={"no_buys_before_et": "11:00"}))
    check("no stock buys before the start time", await stock(empty, dollar_amount="50"), "before 11:00")
    check("no option buys before the start time", await option(empty, price="0.52"), "before 11:00")
    check("early stocks can still be sold", await stock(busy, symbol="AMD", side="sell", quantity="3"), None)
    check("early options can still be sold", await option(empty, side="sell", effect="close", price="0.20"), None)
    mh.before_buying_opens = lambda *a, **k: False
    check("buying starts on time", await stock(empty, dollar_amount="50"), None)
    # Cleared, or the later checks would fail when run before 11:00.
    for bot in ("gate-stock", "gate-option"):
        own = SettingsService(bot)
        own.write_limits(own.read_limits().model_copy(update={"no_buys_before_et": None}))
    mh.before_buying_opens, rules.is_market_hours = real_wait, real_hours

    breaks = {
        "2026-12-24 11:59": False, "2026-12-24 12:00": True, "2026-12-28 15:30": False, "2026-12-31 15:30": True,
        "2027-01-08 14:59": False, "2027-01-08 15:00": True, "2026-12-25 12:30": False, "2026-12-24 06:00": False,
    }
    same("last hour before a break", {t: mh.before_long_break(et(t)) for t in breaks}, breaks)
    rules.is_market_hours = lambda limits=None: True
    real_break, mh.before_long_break = mh.before_long_break, lambda *a, **k: True
    check("rule is off by default", await stock(empty, dollar_amount="50"), None)
    for bot in ("gate-stock", "gate-option"):
        own = SettingsService(bot)
        own.write_limits(own.read_limits().model_copy(update={"no_buys_before_break": True}))
    check("no stock buys before a break", await stock(empty, dollar_amount="50"), "before a weekend or holiday")
    check("no option buys before a break", await option(empty, price="0.52"), "before a weekend or holiday")
    check("stocks can still be sold", await stock(busy, symbol="AMD", side="sell", quantity="3"), None)
    check("options can still be sold", await option(empty, side="sell", effect="close", price="0.20"), None)
    paper = await allocation.check_paper_order(
        "place_equity_order", {"symbol": "NVDA", "side": "buy", "type": "market", "dollar_amount": "50"},
        client=empty, bot_id="gate-stock", run_id=None,
    )
    check("paper follows the same rule", paper[0], "before a weekend or holiday")
    mh.before_long_break = lambda *a, **k: False
    check("buying resumes afterwards", await stock(empty, dollar_amount="50"), None)
    mh.before_long_break, rules.is_market_hours = real_break, real_hours

    class Contracts:
        async def call_tool(self, name, args=None):
            data = (
                {"instruments": [{"id": "c1", "chain_symbol": "F", "expiration_date": expiry, "strike_price": "12.5", "type": "put"}]}
                if name == "get_option_instruments"
                else {"results": [{"quote": {"instrument_id": "c1", "mark_price": "0.30", "bid_price": "0.28"}}]}
            )
            return {"ok": True, "result": {"data": data}}

    for cost in (0.5, 50.0):
        row = (await enrich_option_positions(Contracts(), [{"option_id": "c1", "symbol": "", "qty": 1.0, "avg_cost": cost}]))[0]
        same(f"live contract, cost {cost}", (row["symbol"], row["type"], row["dte"], row["pnl_pct"], row["pnl"]), ("F", "put", 30, -40.0, -20.0))

    # --- a cycle that sat through the computer sleeping
    from datetime import datetime, timezone

    def started(run_id, minutes):
        when = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        with Store().connect() as conn:
            conn.execute("UPDATE agent_runs SET started_at = ? WHERE id = ?", (when, run_id))

    rules.is_market_hours = lambda limits=None: True
    started(stock_run, 10)
    started(option_run, 10)
    check("a ten minute cycle may still buy", await option(empty, price="0.52"), None)
    started(stock_run, 16)
    started(option_run, 61)
    check("an old cycle cannot buy stock", await stock(empty, dollar_amount="20"), "data is old")
    check("an old cycle cannot sell stock", await stock(busy, symbol="AMD", side="sell", quantity="3"), "data is old")
    check("an old cycle cannot trade options", await option(empty, side="sell", effect="close", price="0.20"), "data is old")
    check(
        "an old cycle can still cancel",
        await check_live_order("cancel_equity_order", {"order_id": "1"}, client=empty, bot_id="gate-stock", run_id=stock_run),
        None,
    )
    paper = await allocation.check_paper_order(
        "place_equity_order", {"symbol": "NVDA", "side": "buy", "type": "market", "dollar_amount": "20"},
        client=empty, bot_id="gate-stock", run_id=stock_run,
    )
    check("paper refuses an old cycle too", paper[0], "data is old")
    unknown = await check_live_order(
        "place_equity_order", {"symbol": "NVDA", "side": "sell", "type": "market", "quantity": "1"},
        client=empty, bot_id="gate-stock", run_id=999999,
    )
    check("an unknown cycle is refused", unknown, "could not be identified")
    check(
        "an order outside any cycle is not aged",
        await check_live_order(
            "place_equity_order", {"symbol": "AMD", "side": "sell", "type": "market", "quantity": "3"},
            client=busy, bot_id="gate-stock", run_id=None,
        ),
        None,
    )

    class SleepsWhileReading(FakeBroker):
        async def call_tool(self, name, args=None):
            if name == "get_portfolio":
                started(stock_run, 90)
            return await super().call_tool(name, args)

    started(stock_run, 1)
    with Store().connect() as conn:
        conn.execute("DELETE FROM agent_events WHERE type = 'order_sent'")
    check("a sleep during the broker reads is caught", await stock(SleepsWhileReading(expiry=expiry), dollar_amount="20"), "data is old")
    rules.is_market_hours = real_hours

    # --- failures say why
    class Broken:
        def __init__(self, result):
            self.result = result

        async def call_tool(self, name, args=None):
            return self.result

    for label, result, words in (
        ("a refused request says why", {"ok": False, "error": "ReadTimeout"}, "readtimeout"),
        ("account numbers are left out", {"ok": False, "error": "account 123456789 is busy"}, "account # is busy"),
        ("a text reply is passed on", {"ok": True, "result": "rate limited"}, "rate limited"),
        ("lettered account ids are left out", {"ok": False, "error": "account 5QT12345 is busy"}, "account # is busy"),
        ("tokens are left out", {"ok": False, "error": "Illegal header value b'Bearer abc.def-ghi'"}, "b'Bearer #'"),
    ):
        try:
            await allocation._fetch(Broken(result), "get_equity_positions")
            got = None
        except allocation.AllocationError as exc:
            got = str(exc)
        check(label, got, words)

    from runner.prompts import finalize_run_record

    class Empty:
        status, result = "error", None

    failed = Store().create_run(bot_id="gate-stock", trigger="test")
    finalize_run_record(Store(), failed, Empty(), bot_id="gate-stock")
    check("a failed cycle records a reason", Store().get_run(failed)["error"], "gave no reason")

    # --- a lookup whose connection never opened is tried again; orders never are
    import httpx

    from src.setup import mcp_client

    class Flaky:
        def __init__(self, *errors):
            self.errors, self.sent = list(errors), 0

        def __call__(self, **kwargs):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kwargs):
            self.sent += 1
            if self.errors:
                raise self.errors.pop(0)
            return httpx.Response(200, json={"result": {}})

    real_client, real_delays = mcp_client.async_client, mcp_client.CONNECT_RETRY_DELAYS
    mcp_client.CONNECT_RETRY_DELAYS = (0.0, 0.0)
    for label, tool, errors, ok, sent in (
        ("a lost connection is tried again", "get_portfolio", [httpx.ConnectError(""), httpx.ConnectTimeout("")], True, 3),
        ("it gives up after three tries", "get_portfolio", [httpx.ConnectError("")] * 3, False, 3),
        ("a lost reply is not retried", "get_portfolio", [httpx.ReadTimeout("")], False, 1),
        ("an order is never retried", "place_equity_order", [httpx.ConnectError("")], False, 1),
        ("a cancel is never retried", "cancel_equity_order", [httpx.ConnectTimeout("")], False, 1),
    ):
        mcp_client.async_client = flaky = Flaky(*errors)
        reply = await mcp_client.MCPClient(token="test").call_tool(tool, {})
        same(label, (reply["ok"], flaky.sent), (ok, sent))
    mcp_client.async_client, mcp_client.CONNECT_RETRY_DELAYS = real_client, real_delays

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    _TMP.cleanup()
    sys.exit(code)

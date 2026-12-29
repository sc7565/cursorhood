"""Stop loss and take profit, checked every few seconds without a model.

A trading cycle runs every few minutes, which suits signals built on hourly candles but
is slow for a falling position. This loop only compares prices with fixed limits and
only ever sells what the account already holds.

It works on every position of the bot's asset class in the Agentic account, including
any the customer opened by hand, because the account does not record who opened them.

A sale needs a fresh quote, a sane spread and the same result on two checks in a row,
so one bad print cannot sell anything.

With a trailing stop, a stock that reaches the take-profit gain is not sold yet. Its
highest price is kept, and it is sold when the price falls a set amount below that.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from src.db.store import Store
from src.trading.market_hours import is_market_hours, opening_time, order_session, to_et

logger = logging.getLogger(__name__)

TRIGGER = "fast_exit"
CHECK_HOLDING = timedelta(seconds=15)
CHECK_EMPTY = timedelta(seconds=60)
# Time for an order to fill before looking at the position again.
_SETTLE = timedelta(seconds=30)
_STALE_ORDER = timedelta(seconds=45)
_MAX_FAILURES = 3
_BACKOFF = timedelta(minutes=5)
# A stock this far below cost is more likely a split than a loss. A person should look.
_SUSPECT_LOSS_PCT = 50.0
_STOCK_SPREAD_PCT = 1.0
_OPTION_SPREAD_PCT = 25.0
_OPTION_SPREAD_USD = 0.10


@dataclass
class Holding:
    key: str
    symbol: str
    qty: float
    available: float
    cost: float
    bid: float | None = None
    ask: float | None = None
    mark: float | None = None
    age: timedelta | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class _State:
    armed: str | None = None
    last_price: float | None = None
    wait_until: datetime | None = None
    failures: int = 0
    # An order whose fate is unknown. It is retried unchanged, so it cannot sell twice.
    unsure: dict[str, Any] | None = None


_states: dict[tuple[str, str], _State] = {}
_next_check: dict[str, datetime] = {}
_account: dict[str, str] = {}


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ the decision


def _usable_price(holding: Holding, asset_class: str, *, regular: bool) -> float | None:
    """The price to judge the holding by, or None when the quote cannot be trusted."""
    bid, ask = holding.bid, holding.ask
    if not bid or not ask or ask < bid or holding.cost <= 0 or holding.age is None:
        return None
    if holding.age > timedelta(minutes=2 if regular else 15):
        return None
    middle = (bid + ask) / 2
    spread_pct = (ask - bid) / middle * 100
    if asset_class == "option":
        if spread_pct > _OPTION_SPREAD_PCT and ask - bid > _OPTION_SPREAD_USD:
            return None
        return holding.mark or middle
    return bid if spread_pct <= _STOCK_SPREAD_PCT else None


def decide(
    holding: Holding,
    asset_class: str,
    *,
    stop_pct: float,
    take_pct: float,
    regular: bool,
    trail_pct: float | None = None,
    high: float | None = None,
) -> str | None:
    """Why the holding should be sold now, or None.

    `trail_pct` applies to stocks. `high` is set once the take-profit gain was reached.
    """
    price = _usable_price(holding, asset_class, regular=regular)
    if price is None:
        return None
    change = (price / holding.cost - 1) * 100
    if asset_class == "equity" and change <= -_SUSPECT_LOSS_PCT:
        logger.warning("%s is %.0f%% below cost. Not selling automatically: check for a stock split.", holding.symbol, -change)
        return None
    if change <= -stop_pct:
        return f"Stop loss: {change:.1f}% against cost."
    if asset_class == "equity" and trail_pct:
        if high and price <= high * (1 - trail_pct / 100):
            fall = (1 - price / high) * 100
            return f"Trailing stop: {change:+.1f}% against cost, {fall:.1f}% below the high of ${high:.2f}."
        return None
    if change >= take_pct:
        return f"Take profit: {change:+.1f}% against cost."
    return None


def _track_highs(bot_id: str, holdings: list[Holding], *, take_pct: float, regular: bool) -> dict[str, float]:
    """Highest price of each stock since it reached the take-profit gain.

    Saved, so a restart does not forget it. A price counts only once two checks in a
    row have seen it. A new average cost means a new position and starts over.
    """
    store, name = Store(), f"bot:{bot_id}:trail"
    saved = json.loads(store.get_state(name) or "{}")
    kept: dict[str, dict[str, float]] = {}
    for holding in holdings:
        entry = saved.get(holding.key)
        if entry and abs(entry["cost"] - holding.cost) > holding.cost * 0.001:
            entry = None
        state = _states.setdefault((bot_id, holding.key), _State())
        price = _usable_price(holding, "equity", regular=regular)
        if price is not None:
            seen = min(price, state.last_price or 0)
            if holding.cost > 0 and seen >= holding.cost * (1 + take_pct / 100) - 1e-9:
                entry = {"cost": holding.cost, "high": max(seen, entry["high"] if entry else 0)}
        state.last_price = price
        if entry:
            kept[holding.key] = entry
    if kept != saved:
        store.set_state(name, json.dumps(kept))
    return {key: entry["high"] for key, entry in kept.items()}


def build_order(holding: Holding, asset_class: str, *, regular: bool, now: datetime) -> dict[str, Any] | None:
    """The sell order, or None when nothing can be sold in this session."""
    if asset_class == "option":
        contracts = int(min(holding.qty, holding.available))
        if contracts < 1 or not regular:
            return None
        return {
            "legs": [{"option_id": holding.key, "side": "sell", "position_effect": "close"}],
            "type": "limit",
            "quantity": str(contracts),
            "price": f"{holding.bid:.2f}",
            "time_in_force": "gfd",
        }
    shares = min(holding.qty, holding.available)
    order = {"symbol": holding.symbol, "side": "sell", "time_in_force": "gfd", "market_hours": order_session(now)}
    if regular:
        return {**order, "type": "market", "quantity": f"{shares:.6f}".rstrip("0").rstrip(".")} if shares > 0 else None
    # Before 9:30 only whole shares and limit orders are accepted.
    if shares < 1:
        return None
    price = holding.bid or 0
    return {**order, "type": "limit", "quantity": str(int(shares)), "limit_price": f"{price:.2f}" if price >= 1 else f"{price:.4f}"}


# ---------------------------------------------------------------------- reading


async def _account_number(client: Any) -> str:
    from src.trading.allocation import AllocationError, _fetch
    from src.trading.trade_history import agentic_account_number

    if "number" not in _account:
        number = agentic_account_number(await _fetch(client, "get_accounts"))
        if not number:
            raise AllocationError("no Agentic account found")
        _account["number"] = number
    return _account["number"]


async def _add_quotes(client: Any, holdings: list[Holding], asset_class: str, now: datetime) -> None:
    from src.simulation.off_hours import _age
    from src.trading.allocation import _data, _fetch

    if asset_class == "option":
        payload = await _fetch(client, "get_option_quotes", {"instrument_ids": [h.key for h in holdings]})
        id_field, times = "instrument_id", ("updated_at",)
    else:
        payload = await _fetch(client, "get_equity_quotes", {"symbols": [h.symbol for h in holdings]})
        id_field, times = "symbol", ("venue_bid_time", "venue_ask_time")
    quotes = {q.get(id_field): q for q in ((r or {}).get("quote") or {} for r in _data(payload).get("results") or [])}
    for holding in holdings:
        quote = quotes.get(holding.key) or {}
        holding.bid, holding.ask = _num(quote.get("bid_price")), _num(quote.get("ask_price"))
        holding.mark = _num(quote.get("mark_price"))
        ages = [_age(quote.get(name), now) for name in times]
        holding.age = None if any(a is None for a in ages) else max(ages)
        if asset_class == "option" and holding.mark and holding.cost:
            # Cost may be quoted per contract. Use the reading nearest the price.
            mark = holding.mark
            holding.cost = min((holding.cost, holding.cost / 100), key=lambda c: max(c, mark) / min(c, mark))


async def live_holdings(client: Any, asset_class: str) -> list[Holding]:
    from src.trading.allocation import _data, _fetch
    from src.trading.options import compact_option_positions

    args = {"account_number": await _account_number(client)}
    if asset_class == "option":
        rows = compact_option_positions(await _fetch(client, "get_option_positions", {**args, "nonzero": True}))
        return [
            Holding(r["option_id"], r.get("symbol") or "", r["qty"], r["qty"], float(r.get("avg_cost") or 0))
            for r in rows
            if r.get("option_id") and r["qty"] > 0
        ]
    out = []
    for row in _data(await _fetch(client, "get_equity_positions", args)).get("positions") or []:
        qty = _num(row.get("quantity")) or 0.0
        if qty > 0 and row.get("symbol"):
            available = _num(row.get("shares_available_for_sells"))
            symbol = str(row["symbol"]).upper()
            out.append(Holding(symbol, symbol, qty, qty if available is None else available, _num(row.get("average_buy_price")) or 0.0))
    return out


def paper_holdings(bot_id: str, asset_class: str) -> list[Holding]:
    from src.simulation.ledger import get_ledger

    out = []
    for position in (get_ledger(bot_id).get("positions") or {}).values():
        if position.get("asset_class") != asset_class:
            continue
        meta = position.get("meta") or {}
        symbol, qty = str(position["symbol"]), float(position.get("qty") or 0)
        key = str(meta.get("option_id") or "") if asset_class == "option" else symbol
        if key and qty > 0:
            out.append(Holding(key, symbol, qty, qty, float(position.get("avg_cost") or 0), meta=meta))
    return out


# ---------------------------------------------------------------------- selling


def _log_run(bot_id: str, symbol: str, action: str, reason: str) -> int:
    store = Store()
    run_id = store.create_run(bot_id=bot_id, trigger=TRIGGER)
    entry = {"action": action, "symbols": [symbol], "reason": reason}
    store.add_event(run_id, "status_log", entry)
    store.finish_run(run_id, "finished", summary=json.dumps(entry))
    return run_id


def _sell_paper(bot_id: str, holding: Holding, asset_class: str, order: dict[str, Any], reason: str) -> bool:
    from src.simulation.ledger import OrderIntent, submit_paper_order

    run_id = _log_run(bot_id, holding.symbol, "sell", reason)
    result = submit_paper_order(
        bot_id,
        OrderIntent(
            symbol=holding.symbol,
            side="sell",
            asset_class=asset_class,
            order_type=order["type"],
            qty=float(order["quantity"]),
            limit_price=holding.bid if order["type"] == "limit" else None,
            reference_price=holding.bid,
            meta=holding.meta,
            intent_key=f"{TRIGGER}:{run_id}:{holding.key}",
            run_id=run_id,
        ),
    )
    return result.get("status") == "filled"


async def _send_live(bot_id: str, client: Any, asset_class: str, order: dict[str, Any], state: _State) -> tuple[bool, str, dict[str, Any]]:
    """(sent, message, order details). Exits still go through the shared order rules."""
    from src.trading.allocation import check_live_order
    from src.trading.trade_history import extract_mcp_data

    tool = "place_option_order" if asset_class == "option" else "place_equity_order"
    details: dict[str, Any] = {}
    refusal = await check_live_order(tool, order, client=client, bot_id=bot_id, run_id=None, details=details)
    if refusal:
        return False, refusal, details
    # Kept until an answer arrives. If this call is cut off, the order may or may not
    # exist, and the retry carries the same ref_id so Robinhood treats it as one order.
    state.unsure = order
    result = await client.call_tool(tool, order)
    if not result.get("ok") and result.get("status") is None:
        return False, f"no reply from Robinhood ({result.get('error')})", details
    state.unsure = None
    payload = extract_mcp_data(result) if result.get("ok") else result.get("error")
    if isinstance(payload, dict) and payload.get("data") and not payload.get("error"):
        return True, "", details
    return False, str(payload)[:300], details


async def _sell_order_open(client: Any, holding: Holding, asset_class: str, now: datetime) -> bool:
    """Whether a sell order is already open. One that is not filling is withdrawn, to be repriced."""
    from src.simulation.off_hours import _age
    from src.trading.allocation import _data, _fetch

    kind = "option" if asset_class == "option" else "equity"
    args = {"account_number": await _account_number(client), "state_group": "open"}
    found = False
    for order in _data(await _fetch(client, f"get_{kind}_orders", args)).get("orders") or []:
        legs = [leg for leg in order.get("legs") or [] if isinstance(leg, dict)]
        if asset_class == "option":
            ours = any(str(leg.get("option_id")) == holding.key and leg.get("side") == "sell" for leg in legs)
        else:
            ours = str(order.get("symbol") or "").upper() == holding.symbol and order.get("side") == "sell"
        found = found or ours
        age = _age(order.get("created_at"), now)
        order_id = order.get("id") or order.get("order_id")
        # An order the customer placed is left alone.
        if ours and order.get("placed_agent") == "agentic" and order_id and age and age > _STALE_ORDER:
            logger.info("Cancelling unfilled sell order for %s to reprice it", holding.symbol)
            await client.call_tool(f"cancel_{kind}_order", {"account_number": args["account_number"], "order_id": order_id})
    return found


def is_due(bot_id: str) -> bool:
    now = datetime.now(timezone.utc)
    return now >= _next_check.get(bot_id, now)


async def check_bot(bot_id: str, client: Any, now: datetime | None = None) -> list[str]:
    """One pass over a bot's holdings. Returns the symbols a sell order was sent for."""
    from src.settings.service import SettingsService
    from src.trading.allocation import record_order_sent

    now = now or datetime.now(timezone.utc)
    settings = SettingsService(bot_id)
    limits = settings.read_limits()
    asset_class = limits.asset_class
    if not limits.fast_exits or asset_class not in ("equity", "option"):
        return []
    if not is_market_hours(now, opens=opening_time(limits.early_start_et, asset_class)):
        return []
    if now < _next_check.get(bot_id, now):
        return []
    paper = settings.read_bot_app().simulation_mode
    if paper and Store().get_active_run(bot_id=bot_id):
        # The paper ledger has one writer at a time.
        return []

    _next_check[bot_id] = now + CHECK_HOLDING
    holdings = paper_holdings(bot_id, asset_class) if paper else await live_holdings(client, asset_class)
    held = {(bot_id, h.key) for h in holdings}
    for key in [k for k in _states if k[0] == bot_id and k not in held]:
        del _states[key]
    trail = limits.trailing_stop_pct if asset_class == "equity" else None
    if not holdings:
        if trail:
            Store().set_state(f"bot:{bot_id}:trail", "{}")
        _next_check[bot_id] = now + CHECK_EMPTY
        return []

    await _add_quotes(client, holdings, asset_class, now)
    regular = is_market_hours(now)
    highs = _track_highs(bot_id, holdings, take_pct=limits.take_profit_pct, regular=regular) if trail else {}
    sold: list[str] = []
    for holding in holdings:
        state = _states.setdefault((bot_id, holding.key), _State())
        if state.wait_until and now < state.wait_until:
            continue
        reason = decide(
            holding, asset_class, stop_pct=limits.stop_loss_pct, take_pct=limits.take_profit_pct, regular=regular,
            trail_pct=trail, high=highs.get(holding.key),
        )
        if reason is None and state.unsure is None:
            state.armed = None
            continue
        if state.unsure is None:
            kind = str(reason).split(":")[0]
            if state.armed != kind:
                state.armed = kind
                continue
        # Option positions do not say how many contracts are tied up in open orders.
        if not paper and state.unsure is None and (asset_class == "option" or holding.available <= 0):
            if await _sell_order_open(client, holding, asset_class, now) or holding.available <= 0:
                continue
        order = state.unsure or build_order(holding, asset_class, regular=regular, now=now)
        if order is None:
            continue
        reason = reason or "Retrying a sell order that had no reply."
        if paper:
            if _sell_paper(bot_id, holding, asset_class, order, reason):
                sold.append(holding.symbol)
            state.armed = None
            continue
        order.setdefault("ref_id", str(uuid.uuid4()))
        sent, message, details = await _send_live(bot_id, client, asset_class, order, state)
        symbol = str(details.get("symbol") or holding.symbol)
        if sent:
            run_id = _log_run(bot_id, symbol, "sell", reason)
            record_order_sent(run_id, "place_option_order" if asset_class == "option" else "place_equity_order", details)
            state.failures, state.wait_until = 0, now + _SETTLE
            sold.append(symbol)
            logger.info("Fast exit for bot %s: sell %s x%s. %s", bot_id, symbol, order["quantity"], reason)
            continue
        state.failures += 1
        logger.warning("Fast exit for bot %s could not sell %s: %s", bot_id, symbol, message)
        if state.failures >= _MAX_FAILURES:
            _log_run(bot_id, symbol, "none", f"{reason} Could not sell after {state.failures} tries: {message}")
            state.failures, state.wait_until, state.unsure = 0, now + _BACKOFF, None
    if sold:
        from src.stats.scorecard import record_trades

        record_trades(bot_id)
    return sold


def sold_today(bot_id: str, symbol: str, now: datetime | None = None) -> bool:
    """Whether this loop sold the symbol today. The slower cycle must not buy it straight back."""
    start = to_et(now or datetime.now(timezone.utc)).replace(hour=0, minute=0, second=0, microsecond=0)
    with Store().connect() as conn:
        rows = conn.execute(
            "SELECT summary FROM agent_runs WHERE bot_id = ? AND trigger = ? AND started_at >= ?",
            (bot_id, TRIGGER, start.astimezone(timezone.utc).isoformat()),
        ).fetchall()
    for row in rows:
        entry = json.loads(row["summary"] or "{}")
        if entry.get("action") == "sell" and symbol.upper() in (entry.get("symbols") or []):
            return True
    return False

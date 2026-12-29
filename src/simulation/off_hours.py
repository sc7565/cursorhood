"""Selling shares while the regular session is closed. Paper trading only.

The normal cycle sleeps until the open, so a stop loss cannot act on overnight news.
This check does, with fixed percentages instead of a model: a stop should not depend
on interpretation, and running a model all night to compare two numbers is waste.

It follows Robinhood's rules for these sessions: whole shares and limit orders only.
Any fraction is left for the next regular session. Buying is never done here.

Overnight quotes are thin, so a sale needs a fresh quote, a tight spread, and the same
result on two checks in a row.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from src.db.store import Store
from src.trading.market_hours import (
    MARKET_CLOSE,
    MARKET_OPEN,
    is_market_hours,
    is_trading_day,
    market_close_on,
    to_et,
)

logger = logging.getLogger(__name__)

CHECK_EVERY = timedelta(minutes=2)
# Overnight, a standing quote often goes several minutes without changing.
_MAX_QUOTE_AGE = timedelta(minutes=15)
_MAX_SPREAD_PCT = 1.0
_PRE_MARKET = time(7, 0)
_OVERNIGHT = time(20, 0)
_EARLY_EVENING_END = time(17, 0)

# (bot, symbol) pairs whose exit condition held on the previous check.
_armed: set[tuple[str, str]] = set()
_eligible: dict[tuple[str, date], bool] = {}


def off_hours_session(now: datetime) -> str | None:
    """`extended`, `overnight`, or None when nothing trades or the market is open.

    Weekends and holidays are left out, although Robinhood trades some stocks then.
    """
    et = to_et(now)
    day, clock = et.date(), et.time()
    if is_market_hours(et):
        return None
    if is_trading_day(day):
        if clock < _PRE_MARKET:
            return "overnight"
        if clock < MARKET_OPEN:
            return "extended"
        evening_end = _OVERNIGHT if market_close_on(day) == MARKET_CLOSE else _EARLY_EVENING_END
        if clock < evening_end:
            return "extended"
    if clock >= _OVERNIGHT and is_trading_day(day + timedelta(days=1)):
        return "overnight"
    return None


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _age(value: Any, now: datetime) -> timedelta | None:
    # Robinhood sends one to nine decimal places; Python reads exactly six reliably.
    text = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), str(value or ""))
    try:
        return now - datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def exit_signal(
    avg_cost: float,
    quote: dict[str, Any],
    now: datetime,
    *,
    stop_pct: float,
    take_pct: float,
) -> tuple[str, float] | None:
    """(reason, limit price) when the position should be sold, judged on the bid."""
    bid, ask = _num(quote.get("bid_price")), _num(quote.get("ask_price"))
    if not bid or not ask or ask < bid or avg_cost <= 0:
        return None
    ages = [_age(quote.get(k), now) for k in ("venue_bid_time", "venue_ask_time")]
    if any(age is None or age > _MAX_QUOTE_AGE for age in ages):
        return None
    if (ask - bid) / ((ask + bid) / 2) * 100 > _MAX_SPREAD_PCT:
        return None
    change = (bid / avg_cost - 1) * 100
    if change <= -stop_pct:
        return f"Off-hours stop loss: {change:.1f}% against cost.", bid
    if change >= take_pct:
        return f"Off-hours take profit: {change:+.1f}% against cost.", bid
    return None


async def _trades_overnight(client: Any, symbol: str, day: date) -> bool:
    from src.trading.allocation import _data, _fetch
    from src.trading.trade_history import agentic_account_number

    key = (symbol, day)
    if key not in _eligible:
        account = agentic_account_number(await _fetch(client, "get_accounts"))
        data = _data(await _fetch(client, "get_equity_tradability", {"account_number": account, "symbols": [symbol]}))
        rows = next((v for v in data.values() if isinstance(v, list)), [])
        _eligible[key] = any(
            r.get("symbol") == symbol and r.get("tradeable") and r.get("all_day_tradability") == "tradable"
            for r in rows
            if isinstance(r, dict)
        )
    return _eligible[key]


async def check_exits(bot_id: str, client: Any, now: datetime | None = None) -> list[str]:
    """Sell held whole shares that crossed a threshold. Returns the symbols sold."""
    from src.settings.service import SettingsService
    from src.simulation.ledger import get_ledger

    now = now or datetime.now(timezone.utc)
    settings = SettingsService(bot_id)
    limits = settings.read_limits()
    if not limits.off_hours_exits or limits.asset_class != "equity":
        return []
    if not settings.read_bot_app().simulation_mode or off_hours_session(now) is None:
        # Live selling off hours is not supported yet, so it is refused here.
        return []

    held = {
        str(p["symbol"]): p
        for p in (get_ledger(bot_id).get("positions") or {}).values()
        if p.get("asset_class") == "equity" and float(p.get("qty") or 0) >= 1
    }
    _armed.difference_update({k for k in _armed if k[0] == bot_id and k[1] not in held})
    if not held:
        return []

    from src.trading.allocation import _data, _fetch

    payload = await _fetch(client, "get_equity_quotes", {"symbols": sorted(held)})
    quotes = {
        q["symbol"]: q for q in ((r or {}).get("quote") or {} for r in _data(payload).get("results") or []) if q.get("symbol")
    }
    sold: list[str] = []
    for symbol, position in held.items():
        key = (bot_id, symbol)
        signal = exit_signal(
            float(position.get("avg_cost") or 0),
            quotes.get(symbol) or {},
            now,
            stop_pct=limits.stop_loss_pct,
            # A trailing stop is left to the fast exits; this loop then only cuts losses.
            take_pct=float("inf") if limits.fast_exits and limits.trailing_stop_pct else limits.take_profit_pct,
        )
        if signal is None or not await _trades_overnight(client, symbol, to_et(now).date()):
            _armed.discard(key)
            continue
        if key not in _armed:
            _armed.add(key)
            continue
        _armed.discard(key)
        if _sell(bot_id, symbol, int(float(position["qty"])), signal[1], signal[0]):
            sold.append(symbol)
    return sold


def _sell(bot_id: str, symbol: str, shares: int, price: float, reason: str) -> bool:
    from src.simulation.ledger import OrderIntent, submit_paper_order
    from src.stats.scorecard import record_trades

    store = Store()
    run_id = store.create_run(bot_id=bot_id, trigger="off_hours")
    result = submit_paper_order(
        bot_id,
        OrderIntent(
            symbol=symbol,
            side="sell",
            order_type="limit",
            qty=float(shares),
            limit_price=price,
            reference_price=price,
            intent_key=f"off_hours:{run_id}:{symbol}",
            run_id=run_id,
        ),
    )
    filled = result.get("ok") and result.get("status") == "filled"
    entry = {"action": "sell" if filled else "none", "symbols": [symbol], "reason": reason}
    if not filled:
        entry["reason"] = f"{reason} Not sold: {result.get('reason') or result.get('status')}"
    store.add_event(run_id, "status_log", entry)
    store.finish_run(run_id, "finished", summary=json.dumps(entry))
    record_trades(bot_id)
    logger.info("Off-hours exit for bot %s: %s x%s at %s (%s)", bot_id, symbol, shares, price, reason)
    return bool(filled)

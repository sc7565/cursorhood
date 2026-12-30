"""Per-bot capital budgets, and the gate every live order passes through.

All bots share one Robinhood Agentic account, so the broker cannot tell their
money apart. A budget (`allocated_capital_usd`) is enforced here instead: before
an opening order is sent, the capital already used by the bot's asset class is
read back from the account and the order is refused if it would go over.

Usage is counted per asset class, because the account does not record which bot
opened a position. Two bots of the same class therefore each see the class total,
which can only make the check stricter.

Anything that cannot be verified is refused. Exits are never blocked by a budget.
"""

from __future__ import annotations

import importlib.util
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from src.paths import PROJECT_ROOT
from src.trading.options import (
    OPTION_MULTIPLIER,
    compact_option_positions,
    option_id_from_args,
    option_is_opening,
    option_side_from_args,
)
from src.trading.trade_history import agentic_account_number, extract_mcp_data

logger = logging.getLogger(__name__)

ORDER_SENT_EVENT = "order_sent"


class AllocationError(RuntimeError):
    """Account state needed to approve an order could not be read."""


@dataclass
class Usage:
    used: float = 0.0
    position_count: int = 0
    held: set[str] = field(default_factory=set)


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _data(payload: Any) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else {}


# ------------------------------------------------------------- capital in use


def equity_cost(rows: list[dict[str, Any]]) -> float:
    total = 0.0
    for row in rows:
        qty, avg = _num(row.get("quantity")), _num(row.get("average_buy_price"))
        if qty and avg:
            total += abs(qty) * avg
    return total


def option_cost(rows: list[dict[str, Any]], market_value: float | None) -> float:
    """Premium paid for open contracts.

    Average cost may be quoted per share or per contract. The reading closest to
    the current market value is used; without one, the larger is assumed.
    """
    raw = sum(abs(float(r["qty"])) * float(r["avg_cost"]) for r in rows if r.get("avg_cost") is not None)
    per_share = raw * OPTION_MULTIPLIER
    if not raw or not market_value or market_value <= 0:
        return per_share
    return min((raw, per_share), key=lambda c: max(c, market_value) / min(c, market_value))


def _open_buy_cost(order: dict[str, Any], asset_class: str) -> float:
    if asset_class == "option":
        legs = [leg for leg in order.get("legs") or [] if isinstance(leg, dict)]
        if legs and not any(
            str(leg.get("side")).lower() == "buy" and str(leg.get("position_effect")).lower() != "close"
            for leg in legs
        ):
            return 0.0
    elif str(order.get("side") or "").lower() != "buy":
        return 0.0

    dollars = order.get("dollar_based_amount")
    dollars = _num(dollars.get("amount") if isinstance(dollars, dict) else dollars)
    if dollars:
        return dollars
    qty = _num(order.get("quantity"))
    filled = _num(order.get("cumulative_quantity") or order.get("processed_quantity")) or 0.0
    price = _num(order.get("price")) or _num(order.get("limit_price")) or _num(order.get("stop_price"))
    if qty is None or price is None:
        raise AllocationError("an open buy order has no readable price")
    return max(qty - filled, 0.0) * price * (OPTION_MULTIPLIER if asset_class == "option" else 1)


def budget_from_snapshot(snapshot: dict[str, Any], limits: Any) -> dict[str, float] | None:
    """Budget block for the prompt. The order gate re-reads the account itself."""
    budget = _num(getattr(limits, "allocated_capital_usd", None))
    if budget is None:
        return None
    from src.stats.portfolio import _position_rows

    asset_class = str(getattr(limits, "asset_class", None) or "equity")
    portfolio = _data(snapshot.get("portfolio"))
    if asset_class == "option":
        value = _num(portfolio.get("options_value"))
        used = max(value or 0.0, option_cost(snapshot.get("option_positions") or [], value))
    elif asset_class == "crypto":
        used = _num(portfolio.get("crypto_value")) or 0.0
    else:
        used = max(
            _num(portfolio.get("equity_value")) or 0.0,
            equity_cost(_position_rows(snapshot.get("positions"))),
        )
    return {
        "allocated_usd": round(budget, 2),
        "used_usd": round(used, 2),
        "available_usd": round(max(budget - used, 0.0), 2),
    }


def _failure_reason(result: dict[str, Any], payload: Any) -> str:
    """Why the broker gave no data, short, printable, and without tokens or account numbers."""
    if not result.get("ok"):
        reason = result.get("error")
    elif isinstance(payload, dict):
        reason = payload.get("error") or payload.get("message")
    else:
        reason = payload
    text = " ".join(str(reason or "no reason given").split())
    text = re.sub(r"(?i)bearer\s+[^\s'\"]+", "Bearer #", text)
    text = re.sub(r"\b(?=(?:[A-Za-z]*\d){5})[A-Za-z0-9]+\b", "#", text)
    return "".join(c for c in text if c.isprintable())[:200]


async def _fetch(client: Any, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    result = await client.call_tool(tool, args or {})
    payload = extract_mcp_data(result) if result.get("ok") else None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise AllocationError(f"{tool} did not return account data: {_failure_reason(result, payload)}")
    return payload


async def account_usage(client: Any, asset_class: str) -> Usage:
    """Capital this asset class ties up now: the larger of cost and value, plus open buys."""
    account = agentic_account_number(await _fetch(client, "get_accounts"))
    if not account:
        raise AllocationError("no Agentic account found")
    args = {"account_number": account}
    portfolio = _data(await _fetch(client, "get_portfolio", args))

    def require_rows(value: float | None, rows: list[Any], what: str) -> None:
        # Holdings we cannot read must stop new buying, not look like an empty account.
        if value and not rows:
            raise AllocationError(f"the account holds {what} that could not be read")

    if asset_class == "crypto":
        # Resting crypto limit orders are not counted here.
        return Usage(used=_num(portfolio.get("crypto_value")) or 0.0)

    if asset_class == "option":
        payload = await _fetch(client, "get_option_positions", {**args, "nonzero": True})
        rows = compact_option_positions(payload)
        value = _num(portfolio.get("options_value"))
        require_rows(value, rows, "options")
        usage = Usage(
            used=max(value or 0.0, option_cost(rows, value)),
            position_count=len(rows),
            held={str(r["option_id"]) for r in rows if r.get("option_id")},
        )
        orders = await _fetch(client, "get_option_orders", {**args, "state_group": "open"})
    else:
        payload = await _fetch(client, "get_equity_positions", args)
        rows = [r for r in _data(payload).get("positions") or [] if isinstance(r, dict) and _num(r.get("quantity"))]
        require_rows(_num(portfolio.get("equity_value")), rows, "shares")
        usage = Usage(
            used=max(_num(portfolio.get("equity_value")) or 0.0, equity_cost(rows)),
            position_count=len(rows),
            held={str(r.get("symbol") or "").upper() for r in rows},
        )
        orders = await _fetch(client, "get_equity_orders", {**args, "state_group": "open"})

    for order in _data(orders).get("orders") or []:
        if isinstance(order, dict):
            usage.used += _open_buy_cost(order, asset_class)
    return usage


# ------------------------------------------------------------------ the order


def is_opening_order(args: dict[str, Any], asset_class: str) -> bool:
    if asset_class == "option":
        return option_is_opening(args)
    return str(args.get("side") or "buy").lower() != "sell"


async def _with_contract_details(client: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Add the underlying, expiry and type, which real option orders omit."""
    option_id = option_id_from_args(args)
    if not option_id:
        raise AllocationError("the order has no option contract id")
    data = _data(await _fetch(client, "get_option_instruments", {"ids": option_id}))
    for row in data.get("instruments") or []:
        if isinstance(row, dict) and str(row.get("id")) == option_id:
            return {
                **args,
                "symbol": row.get("chain_symbol"),
                "expiration_date": row.get("expiration_date"),
                "option_type": row.get("type"),
                "strike_price": row.get("strike_price"),
            }
    raise AllocationError("the option contract could not be looked up")


async def _with_option_price(client: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Price a paper option at the ask to buy and the bid to sell, as a real fill would be."""
    option_id = option_id_from_args(args)
    data = _data(await _fetch(client, "get_option_quotes", {"instrument_ids": [option_id]}))
    side = "ask_price" if option_side_from_args(args).startswith("buy") else "bid_price"
    for row in data.get("results") or []:
        quote = (row or {}).get("quote") or {}
        price = _num(quote.get(side))
        if str(quote.get("instrument_id")) == option_id and price:
            return {**args, "reference_price": price}
    raise AllocationError("no quote for the option contract")


async def _with_reference_price(client: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Add a live quote to orders whose own price does not bound the cost.

    Never skip it because the model sent a price: a market order ignores that price.
    """
    if (_num(args.get("dollar_amount")) or 0) > 0 or str(args.get("type") or "").lower() in ("limit", "stop_limit"):
        return args
    symbol = str(args.get("symbol") or "").upper()
    data = _data(await _fetch(client, "get_equity_quotes", {"symbols": [symbol]}))
    for row in data.get("results") or []:
        quote = (row or {}).get("quote") or {}
        prices = [p for p in (_num(quote.get("ask_price")), _num(quote.get("last_trade_price"))) if p]
        if str(quote.get("symbol") or "").upper() == symbol and prices:
            return {**args, "reference_price": max(prices)}
    raise AllocationError(f"no quote for {symbol}")


@lru_cache(maxsize=1)
def _rules():
    path = PROJECT_ROOT / ".cursor" / "hooks" / "check_trade.py"
    spec = importlib.util.spec_from_file_location("cursorhood_check_trade", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Risk hook is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def realized_today(client: Any, asset_class: str) -> float:
    """Profit or loss on positions of this class closed since midnight New York time."""
    accounts = _data(await _fetch(client, "get_accounts")).get("accounts") or []
    account = next((a for a in accounts if isinstance(a, dict) and a.get("agentic_allowed")), None)
    if not account:
        raise AllocationError("no Agentic account found")
    data = _data(
        await _fetch(
            client,
            "get_realized_pnl",
            {
                "account_number": account.get("rhs_account_number") or account.get("account_number"),
                "span": "day",
                "asset_classes": [asset_class],
            },
        )
    )
    total = _num(data.get("total_returns"))
    if total is None:
        raise AllocationError("today's realized profit and loss could not be read")
    return total


def with_session(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Tag a stock order with the session it is sent in, so the model cannot get it wrong."""
    if name not in ("review_equity_order", "place_equity_order"):
        return args
    from src.trading.market_hours import order_session

    return {**args, "market_hours": order_session()}


def _log_refusal(run_id: int, refusal: str) -> None:
    from src.db.store import Store

    try:
        Store().add_event(run_id, "hook_deny", {"message": refusal})
    except sqlite3.IntegrityError:  # no such cycle; the order is refused all the same
        logger.warning("Refused an order from unknown cycle %s: %r", run_id, refusal)


async def check_live_order(
    name: str,
    args: dict[str, Any],
    *,
    client: Any,
    bot_id: str,
    run_id: int | None,
    details: dict[str, Any] | None = None,
) -> str | None:
    """Reason to refuse a live order, or None when it may be sent.

    `details`, when given, receives the order with its contract terms filled in.
    """
    refusal = await _refusal(name, args, client=client, bot_id=bot_id, run_id=run_id, details=details)
    if refusal and run_id is not None:
        _log_refusal(run_id, refusal)
    return refusal


async def _refusal(
    name: str,
    args: dict[str, Any],
    *,
    client: Any,
    bot_id: str,
    run_id: int | None,
    details: dict[str, Any] | None = None,
) -> str | None:
    from src.settings.service import SettingsService
    from src.trading.crypto import crypto_order_notional
    from src.trading.mcp_tools import asset_class_for_tool, is_cancel_order_tool

    try:
        limits = SettingsService(bot_id).read_limits()
        asset_class = asset_class_for_tool(name)
        placing = not is_cancel_order_tool(name) and "exercise" not in name.lower()
        checked = dict(args)
        if placing and asset_class == "option":
            legs = args.get("legs")
            if not (isinstance(legs, list) and len(legs) == 1 and isinstance(legs[0], dict)):
                return "Only single-leg option orders are allowed."
            checked = await _with_contract_details(client, checked)
        elif placing and asset_class == "equity" and is_opening_order(args, asset_class):
            checked = await _with_reference_price(client, checked)

        if details is not None:
            details.update(checked)
        rules = _rules()
        decision = rules.evaluate_trade(name, checked, bot_id=bot_id, run_id=run_id)
        if decision.permission != "allow":
            return decision.message or "Order refused by the risk check."
        if not placing or not is_opening_order(args, asset_class):
            return None

        from src.trading.fast_exits import sold_today

        if checked.get("symbol") and sold_today(bot_id, str(checked["symbol"])):
            return f"{checked['symbol']} was sold on a stop loss or take profit today. Buy it again tomorrow at the earliest."
        lost = -await realized_today(client, asset_class)
        if lost >= limits.max_daily_loss_usd:
            return f"Daily loss limit reached: ${lost:,.2f} lost today, limit ${limits.max_daily_loss_usd:,.2f}. Selling is still allowed."
        usage = await account_usage(client, asset_class)
        key = option_id_from_args(args) if asset_class == "option" else str(args.get("symbol") or "").upper()
        if asset_class != "crypto" and key not in usage.held and usage.position_count >= limits.max_open_positions:
            return f"Max open positions ({limits.max_open_positions}) reached."

        # Asked again at each way out: the computer can sleep during the broker reads above.
        budget = limits.allocated_capital_usd
        if budget is None:
            return rules.stale_cycle_reason(run_id)
        if asset_class == "crypto":
            cost = crypto_order_notional(checked)
        elif asset_class == "option":
            cost = rules.option_notional(checked)
        else:
            cost = rules.equity_notional(checked)
        if cost is None:
            return "Order cost could not be determined, so it cannot be checked against the budget."
        if usage.used + cost > budget + 0.005:
            return (
                f"Over budget: this bot is allocated ${budget:,.2f}, ${usage.used:,.2f} is in use, "
                f"and this order needs ${cost:,.2f}."
            )
        return rules.stale_cycle_reason(run_id)
    except Exception as exc:
        logger.warning("Order check failed for bot %s: %s", bot_id, exc)
        return f"Order not sent: the pre-trade check could not finish ({exc})."


async def check_paper_order(
    name: str,
    args: dict[str, Any],
    *,
    client: Any,
    bot_id: str,
    run_id: int | None,
) -> tuple[str | None, dict[str, Any]]:
    """Apply the live order rules to a paper order.

    Returns the refusal, if any, and the order with the contract terms and price the
    paper broker needs. Budget, position count and daily loss are checked by the
    paper broker against the paper account.
    """
    from src.trading.mcp_tools import asset_class_for_tool, is_cancel_order_tool

    refusal: str | None = None
    checked = dict(args)
    try:
        if not is_cancel_order_tool(name) and asset_class_for_tool(name) == "option":
            if len(args.get("legs") or []) > 1:
                refusal = "Only single-leg option orders are allowed."
            else:
                checked = await _with_option_price(client, await _with_contract_details(client, checked))
        elif not is_cancel_order_tool(name) and asset_class_for_tool(name) == "equity":
            if is_opening_order(args, "equity"):
                checked = await _with_reference_price(client, checked)
        if refusal is None:
            decision = _rules().evaluate_trade(name, checked, bot_id=bot_id, run_id=run_id, rules_only=True)
            if decision.permission != "allow":
                refusal = decision.message or "Order refused by the risk check."
            elif not is_cancel_order_tool(name) and is_opening_order(args, asset_class_for_tool(name)):
                from src.trading.fast_exits import sold_today

                if checked.get("symbol") and sold_today(bot_id, str(checked["symbol"])):
                    refusal = f"{checked['symbol']} was sold on a stop loss or take profit today."
    except Exception as exc:
        logger.warning("Paper order check failed for bot %s: %s", bot_id, exc)
        refusal = f"Paper order not placed: the pre-trade check could not finish ({exc})."
    if refusal and run_id is not None:
        _log_refusal(run_id, refusal)
    return refusal, checked


def record_order_sent(run_id: int | None, name: str, args: dict[str, Any] | None = None) -> None:
    """Mark a live order as sent. Order spacing is measured from these events."""
    if run_id is None:
        return
    from src.db.store import Store

    Store().add_event(run_id, ORDER_SENT_EVENT, {"name": name, "input": args or {}})


__all__ = [
    "AllocationError",
    "Usage",
    "account_usage",
    "budget_from_snapshot",
    "check_live_order",
    "check_paper_order",
    "is_opening_order",
    "realized_today",
    "record_order_sent",
    "with_session",
]

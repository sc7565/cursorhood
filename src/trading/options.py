"""Single-leg options support: chains, instruments, quotes, positions, orders.

Chains are never prefetched wholesale — ``compact_chain`` bounds them to
near-the-money strikes across a few expiries so an on-demand agent call stays
within the prompt budget.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime
from typing import Any

from src.trading.trade_history import extract_mcp_data

logger = logging.getLogger(__name__)

OPTION_MULTIPLIER = 100
MAX_CHAIN_EXPIRIES = 3
MAX_CHAIN_STRIKES = 8


async def _call(tool: str, args: dict[str, Any] | None = None) -> Any | None:
    from src.setup.mcp_client import MCPClient

    result = await MCPClient().call_tool(tool, args or {})
    if not result.get("ok"):
        logger.debug("Robinhood %s failed: %s", tool, result.get("error"))
        return None
    return extract_mcp_data(result)


async def get_option_level_upgrade_info() -> Any | None:
    return await _call("get_option_level_upgrade_info")


async def get_option_chains(symbol: str) -> Any | None:
    return await _call("get_option_chains", {"symbol": symbol})


async def get_option_instruments(symbol: str, **filters: Any) -> Any | None:
    return await _call("get_option_instruments", {"symbol": symbol, **filters})


async def get_option_quotes(option_ids: list[str]) -> Any | None:
    ids = [str(i) for i in option_ids if i]
    if not ids:
        return None
    return await _call("get_option_quotes", {"instrument_ids": ids})


async def get_option_positions(account_number: str | None = None) -> Any | None:
    args = {"account_number": account_number} if account_number else {}
    return await _call("get_option_positions", args)


async def get_option_orders(account_number: str | None = None) -> Any | None:
    args = {"account_number": account_number} if account_number else {}
    return await _call("get_option_orders", args)


async def get_option_historicals(option_id: str, **args: Any) -> Any | None:
    return await _call("get_option_historicals", {"option_id": option_id, **args})


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # "nan" and "inf" would slip past every size limit.
    return number if math.isfinite(number) else None


def _rows(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    for key in (*keys, "results", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return [r for r in value if isinstance(r, dict)]
        if isinstance(value, dict):
            nested = _rows(value, *keys)
            if nested:
                return nested
    return []


def parse_expiry(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def days_to_expiry(value: Any, today: date | None = None) -> int | None:
    expiry = parse_expiry(value)
    if expiry is None:
        return None
    return (expiry - (today or date.today())).days


def compact_option_positions(payload: Any) -> list[dict[str, Any]]:
    """Option holdings for the Context block: expiry, strike, type, qty, mark, P/L."""
    out: list[dict[str, Any]] = []
    for row in _rows(payload, "positions", "option_positions"):
        qty = _to_float(row.get("quantity") or row.get("qty"))
        if qty is None or qty == 0:
            continue
        entry: dict[str, Any] = {
            "symbol": str(row.get("chain_symbol") or row.get("symbol") or "").upper(),
            "qty": qty,
        }
        expiry = row.get("expiration_date") or row.get("expiry")
        if expiry:
            entry["expiry"] = str(expiry)[:10]
            dte = days_to_expiry(expiry)
            if dte is not None:
                entry["dte"] = dte
        strike = _to_float(row.get("strike_price") or row.get("strike"))
        if strike is not None:
            entry["strike"] = strike
        option_type = row.get("option_type") or row.get("type")
        if option_type:
            entry["type"] = str(option_type).lower()
        cost = _to_float(row.get("average_price") or row.get("average_open_price"))
        if cost is not None:
            entry["avg_cost"] = cost
        mark = _to_float(row.get("mark_price") or row.get("last_price") or row.get("price"))
        if mark is not None:
            entry["mark"] = mark
        if cost is not None and mark is not None:
            entry["pnl"] = round((mark - cost) * qty * OPTION_MULTIPLIER, 2)
        option_id = row.get("option_id") or row.get("instrument_id") or row.get("id")
        if option_id:
            entry["option_id"] = str(option_id)
        out.append(entry)
    return out


async def enrich_option_positions(client: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add contract terms, today's price and percent gain, looked up by contract id."""
    ids = [r["option_id"] for r in rows if r.get("option_id")]
    if not ids:
        return rows

    async def fetch(tool: str, args: dict[str, Any]) -> list[dict[str, Any]]:
        result = await client.call_tool(tool, args)
        return _rows(extract_mcp_data(result), "instruments", "results") if result.get("ok") else []

    terms = {str(r.get("id")): r for r in await fetch("get_option_instruments", {"ids": ",".join(ids)})}
    quotes = {
        str(q.get("instrument_id")): q
        for q in (r.get("quote") or {} for r in await fetch("get_option_quotes", {"instrument_ids": ids}))
    }
    for row in rows:
        term, quote = terms.get(row.get("option_id")), quotes.get(row.get("option_id"))
        if term:
            row.update(
                symbol=str(term.get("chain_symbol") or row["symbol"]).upper(),
                expiry=str(term.get("expiration_date"))[:10],
                dte=days_to_expiry(term.get("expiration_date")),
                strike=_to_float(term.get("strike_price")),
                type=term.get("type"),
            )
        mark = _to_float((quote or {}).get("mark_price"))
        cost = row.get("avg_cost")
        if mark:
            row["mark"], row["bid"] = mark, _to_float(quote.get("bid_price"))
            if cost:
                # Cost may be quoted per contract. Use the reading nearest the price.
                per_share = min((cost, cost / OPTION_MULTIPLIER), key=lambda c: max(c, mark) / min(c, mark))
                row["avg_cost"] = round(per_share, 4)
                row["pnl"] = round((mark - per_share) * row["qty"] * OPTION_MULTIPLIER, 2)
                row["pnl_pct"] = round((mark / per_share - 1) * 100, 2)
    return rows


def compact_chain(
    payload: Any,
    *,
    underlying_price: float | None = None,
    max_expiries: int = MAX_CHAIN_EXPIRIES,
    max_strikes: int = MAX_CHAIN_STRIKES,
) -> list[dict[str, Any]]:
    """Bound a chain to near-the-money strikes across the nearest expiries."""
    rows = _rows(payload, "chains", "instruments", "options")
    if not rows:
        return []

    by_expiry: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        expiry = str(row.get("expiration_date") or row.get("expiry") or "")[:10]
        if not expiry:
            continue
        by_expiry.setdefault(expiry, []).append(row)

    out: list[dict[str, Any]] = []
    for expiry in sorted(by_expiry)[:max_expiries]:
        contracts = by_expiry[expiry]
        if underlying_price is not None:
            contracts = sorted(
                contracts,
                key=lambda r: abs((_to_float(r.get("strike_price") or r.get("strike")) or 0) - underlying_price),
            )
        contracts = contracts[:max_strikes]
        for row in contracts:
            entry: dict[str, Any] = {"expiry": expiry}
            strike = _to_float(row.get("strike_price") or row.get("strike"))
            if strike is not None:
                entry["strike"] = strike
            option_type = row.get("option_type") or row.get("type")
            if option_type:
                entry["type"] = str(option_type).lower()
            for source, target in (
                ("bid_price", "bid"),
                ("ask_price", "ask"),
                ("mark_price", "mark"),
                ("open_interest", "oi"),
                ("volume", "volume"),
            ):
                number = _to_float(row.get(source))
                if number is not None:
                    entry[target] = number
            if row.get("id") or row.get("option_id"):
                entry["option_id"] = str(row.get("option_id") or row.get("id"))
            out.append(entry)
    return out


def first_option_leg(args: dict[str, Any]) -> dict[str, Any]:
    """Robinhood `place_option_order` puts the contract on `legs`, not top-level `symbol`."""
    legs = args.get("legs")
    if isinstance(legs, list):
        for row in legs:
            if isinstance(row, dict):
                return row
    if isinstance(legs, dict):
        return legs
    return {}


def _order_fields(args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """(where the broker reads the contract, side and effect, whether that is a leg).

    Once an order has `legs`, even an empty one, nothing outside them may stand in.
    """
    if args.get("legs") is None:
        return args, False
    return first_option_leg(args), True


def option_id_from_args(args: dict[str, Any]) -> str:
    leg, has_legs = _order_fields(args)
    if has_legs:
        raw = leg.get("option_id") or leg.get("instrument_id") or leg.get("id") or leg.get("option") or ""
    else:
        raw = args.get("option_id") or args.get("instrument_id") or ""
    text = str(raw).strip()
    if "/" in text:
        text = text.rstrip("/").split("/")[-1]
    return text


def option_symbol_from_args(args: dict[str, Any]) -> str:
    leg = first_option_leg(args)
    return str(
        args.get("symbol")
        or args.get("chain_symbol")
        or args.get("underlying")
        or args.get("instrument")
        or leg.get("symbol")
        or leg.get("chain_symbol")
        or leg.get("underlying")
        or ""
    ).upper()


def option_side_from_args(args: dict[str, Any]) -> str:
    # With legs, only the leg says buy or sell. A top-level `direction` is debit or credit.
    source, _ = _order_fields(args)
    return str(source.get("side") or source.get("direction") or "buy").strip().lower()


def option_meta_from_args(args: dict[str, Any]) -> dict[str, Any]:
    leg = first_option_leg(args)
    raw_type = str(args.get("option_type") or leg.get("option_type") or "").lower()
    if raw_type not in ("call", "put"):
        cand = str(leg.get("type") or "").lower()
        raw_type = cand if cand in ("call", "put") else ""
    return {
        "option_id": option_id_from_args(args) or None,
        "expiry": str(
            args.get("expiration_date")
            or args.get("expiry")
            or leg.get("expiration_date")
            or leg.get("expiry")
            or ""
        )[:10]
        or None,
        "strike": _to_float(
            args.get("strike_price") or args.get("strike") or leg.get("strike_price") or leg.get("strike")
        ),
        "type": raw_type or None,
    }


def option_order_notional(args: dict[str, Any]) -> float | None:
    """Premium x 100 x contracts for a place_option_order argument payload."""
    qty = _to_float(args.get("quantity") or args.get("contracts") or args.get("qty"))
    price = _to_float(
        args.get("price")
        or args.get("limit_price")
        or args.get("premium")
        or args.get("ask_price")
    )
    if qty is None or price is None:
        return None
    return abs(qty) * price * OPTION_MULTIPLIER


def option_is_closing(args: dict[str, Any]) -> bool:
    """True when the order only reduces a position the account already holds."""
    if option_side_from_args(args) in ("sell_to_close", "buy_to_close"):
        return True
    source, _ = _order_fields(args)
    return str(source.get("position_effect") or "").strip().lower() == "close"


def option_is_opening(args: dict[str, Any]) -> bool:
    return not option_is_closing(args)


def option_side_is_sell(args: dict[str, Any]) -> bool:
    """True for selling premium. Selling to close a long contract does not count."""
    if option_is_closing(args):
        return False
    return option_side_from_args(args).startswith(("sell", "short"))

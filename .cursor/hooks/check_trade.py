#!/usr/bin/env python3
"""Cursor hook: enforce limits.yaml before Robinhood trade MCP calls."""
from __future__ import annotations

import json
import math
import sys
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# Set when the caller knows which bot is trading. Without it, the latest running
# cycle is used, which is ambiguous while several bots run at once.
_CALLER: ContextVar[tuple[str | None, int | None]] = ContextVar("caller", default=(None, None))

# A cycle reads prices when it starts. One that sat through the computer sleeping
# can come back an hour later, and its run timeout does not count the sleep.
MAX_CYCLE_AGE = timedelta(minutes=15)


def active_bot_id() -> str:
    if _CALLER.get()[0]:
        return str(_CALLER.get()[0])
    from src.db.migrate import DEFAULT_BOT_ID
    from src.db.store import Store

    active = Store().get_active_run()
    return active.get("bot_id", DEFAULT_BOT_ID) if active else DEFAULT_BOT_ID


def active_run_id() -> int | None:
    if _CALLER.get()[0]:
        return _CALLER.get()[1]
    from src.db.store import Store

    active = Store().get_active_run()
    return int(active["id"]) if active else None


def load_limits() -> dict:
    try:
        from src.settings.service import SettingsService

        return SettingsService(active_bot_id()).read_limits().model_dump()
    except Exception:
        pass
    limits_path = ROOT / "config" / "limits.yaml"
    if not limits_path.exists():
        return {}
    return yaml.safe_load(limits_path.read_text(encoding="utf-8")) or {}


def load_bot_app() -> dict:
    try:
        from src.settings.service import SettingsService

        return SettingsService(active_bot_id()).read_bot_app().model_dump()
    except Exception:
        return {}


def is_market_hours(limits: dict | None = None) -> bool:
    """Open for this bot, which may start before 9:30. Without limits, the regular session."""
    from src.trading.market_hours import MARKET_OPEN, opening_time
    from src.trading.market_hours import is_market_hours as _is_market_hours

    opens = opening_time(limits.get("early_start_et"), limits.get("asset_class") or "equity") if limits else MARKET_OPEN
    return _is_market_hours(opens=opens)


def log_hook(event_type: str, payload: dict) -> None:
    try:
        from src.db.store import Store

        Store().log_hook_event(event_type, payload)
    except Exception:
        pass


class TradeDecision(Exception):
    """Allow, deny, or paper-fill a write tool without exiting the process."""

    def __init__(self, permission: str, message: str = "") -> None:
        super().__init__(message)
        self.permission = permission
        self.message = message


def deny(message: str) -> None:
    raise TradeDecision("deny", message)


def allow() -> None:
    raise TradeDecision("allow", "")


def simulated(message: str) -> None:
    raise TradeDecision("simulated", message)


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def snapshot_quotes(run_id: int | None):
    if run_id is None:
        return None
    from src.db.store import Store

    for ev in Store().get_events(run_id):
        if ev.get("type") == "portfolio_snapshot":
            return (ev.get("payload") or {}).get("quotes")
    return None


def simulate_order(tool_name: str, args: dict, asset_class: str, limits: dict) -> None:
    """Route a would-be live order into the paper broker, then deny the real call."""
    if "exercise" in tool_name.lower():
        deny("Simulation mode — option exercise is not modeled by the paper broker.")
    try:
        from src.simulation.ledger import OrderIntent, cancel_paper_orders, submit_paper_order
        from src.trading.options import option_meta_from_args, option_side_from_args

        bot_id = active_bot_id()
        run_id = active_run_id()
        symbol = order_symbol(args, asset_class)
        side = option_side_from_args(args) if asset_class == "option" else str(args.get("side") or "buy").lower()
        meta = option_meta_from_args(args) if asset_class == "option" else {}

        if "cancel_" in tool_name.lower():
            cancelled = cancel_paper_orders(bot_id, order_id=args.get("order_id"), symbol=symbol or None)
            simulated(
                f"Simulation mode — cancelled {len(cancelled)} resting paper order(s); "
                "nothing was sent to Robinhood."
            )

        intent = OrderIntent(
            symbol=symbol,
            side=side,
            asset_class=asset_class,
            order_type=args.get("type") or args.get("order_type") or "market",
            qty=_optional_float(args.get("quantity") or args.get("contracts")),
            notional=_optional_float(
                args.get("dollar_amount")
                or args.get("notional")
                or args.get("amount")
                or args.get("amount_usd")
            ),
            limit_price=_optional_float(args.get("limit_price") or args.get("price")),
            stop_price=_optional_float(args.get("stop_price")),
            reference_price=_optional_float(args.get("reference_price")),
            meta=meta,
            intent_key=f"hook:{run_id}:{symbol}:{side}:{tool_name}",
            run_id=run_id,
        )
        if intent.qty is None and intent.notional is None:
            intent.notional = _float(limits.get("max_order_notional_usd"))
        result = submit_paper_order(bot_id, intent, snapshot_quotes(run_id))
        if not result.get("ok"):
            deny(f"Simulation mode — paper order rejected: {result.get('reason')}")
        simulated(
            "Simulation mode — order recorded in paper ledger only, not sent to Robinhood."
        )
    except TradeDecision:
        raise
    except Exception:
        pass
    simulated("Simulation mode — order recorded in paper ledger only, not sent to Robinhood.")


def _optional_float(value):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # "nan" and "inf" would slip past every size limit.
    return number if math.isfinite(number) else None


def order_symbol(args: dict, asset_class: str) -> str:
    if asset_class == "crypto":
        from src.trading.crypto import normalize_pair

        return normalize_pair(
            args.get("symbol") or args.get("pair") or args.get("currency_pair") or ""
        )
    if asset_class == "option":
        from src.trading.options import option_id_from_args, option_symbol_from_args

        return option_symbol_from_args(args) or option_id_from_args(args)
    return str(
        args.get("symbol")
        or args.get("chain_symbol")
        or args.get("underlying")
        or args.get("instrument")
        or ""
    ).upper()


def configured_asset_class(limits: dict) -> str:
    raw = str(limits.get("asset_class") or "").strip().lower()
    if raw in ("equity", "option", "crypto"):
        return raw
    if limits.get("crypto_enabled"):
        return "crypto"
    if limits.get("options_enabled"):
        return "option"
    return "equity"


def equity_notional(args: dict) -> float | None:
    """Dollar size of an equity order, or None when it has no usable price.

    Only a price that bounds the fill counts. A market order has none of its own,
    so it is sized from the quote the gate adds as `reference_price`.
    """
    dollars = _optional_float(args.get("dollar_amount"))
    if dollars is not None and dollars > 0:
        return dollars
    qty = _optional_float(args.get("quantity"))
    order_type = str(args.get("type") or "").lower()
    if order_type in ("limit", "stop_limit"):
        keys = ("limit_price",)
    elif order_type == "stop_market":
        keys = ("stop_price", "reference_price")
    elif order_type:
        keys = ("reference_price",)
    else:  # advanced (two-legged) orders have no type
        keys = ("take_profit_limit_price", "stop_loss_stop_price", "reference_price")
    prices = [_optional_float(args.get(key)) for key in keys]
    prices = [p for p in prices if p]
    if qty is None or not prices:
        return None
    return abs(qty) * max(prices)


def option_notional(args: dict) -> float | None:
    from src.trading.options import option_order_notional

    return option_order_notional(args)


def check_equity(args: dict, limits: dict) -> None:
    if limits.get("market_hours_only") and not is_market_hours(limits):
        deny("Market hours only — this bot's trading day is closed.")

    if not is_market_hours():
        # Robinhood's rules outside 9:30-16:00. A refused order is clearer than a queued one.
        qty = _optional_float(args.get("quantity"))
        if args.get("dollar_amount") or str(args.get("type") or "").lower() != "limit" or not qty or qty != int(qty):
            deny(
                "Outside regular hours only limit orders for whole shares work. "
                "Use type limit with a whole-number quantity, or wait for the 9:30 ET open."
            )

    symbol = order_symbol(args, "equity")
    allowed = [s.upper() for s in limits.get("allowed_symbols") or []]
    if allowed and symbol and symbol not in allowed:
        deny(f"Symbol {symbol} not in allowed list: {', '.join(allowed)}")

    # The cap limits new risk. An exit must never be blocked for being too large.
    if str(args.get("side") or "buy").lower() == "sell":
        return
    if args.get("notional") or args.get("amount"):
        deny("Size a buy with quantity or dollar_amount only.")
    if args.get("quantity") not in (None, "") and args.get("dollar_amount") not in (None, ""):
        deny("Give quantity or dollar_amount, not both.")
    if str(args.get("type") or "").lower() == "market" and (args.get("limit_price") or args.get("stop_price")):
        deny("A market order takes no limit_price or stop_price. Remove it, or use type limit.")
    max_order = _float(limits.get("max_order_notional_usd"))
    notional = equity_notional(args)
    if max_order and notional is None:
        deny("Order size in dollars is unknown. Use dollar_amount or a limit price.")
    if max_order and notional > max_order:
        deny(f"Order notional ${notional:.2f} exceeds max ${max_order:.2f}")


def check_option(args: dict, limits: dict, tool_name: str = "") -> None:
    if not limits.get("options_enabled"):
        deny("Options trading is disabled for this bot (limits.options_enabled = false).")

    if "exercise" in tool_name.lower():
        # Exercising converts a contract into 100 shares of stock; that is a much
        # larger position than the premium-based notional caps contemplate.
        deny("Exercising options is not permitted by this bot — close the contract instead.")

    # A closing first leg must not carry other legs past the entry rules.
    if isinstance(args.get("legs"), list) and len(args["legs"]) > 1:
        deny("Only single-leg option orders are allowed.")

    if limits.get("market_hours_only") and not is_market_hours():
        deny("Market hours only — the regular US session is closed.")

    from src.trading.options import (
        days_to_expiry,
        option_is_closing,
        option_meta_from_args,
        option_side_is_sell,
        option_symbol_from_args,
    )

    # Entry rules must not trap the bot in a contract it needs to get out of.
    if option_is_closing(args):
        return

    symbol = option_symbol_from_args(args)
    allowed = [s.upper() for s in limits.get("allowed_symbols") or []]
    if allowed and not symbol:
        deny("The option's underlying could not be verified against the allowed list.")
    if allowed and symbol not in allowed:
        deny(f"Underlying {symbol} not in allowed list: {', '.join(allowed)}")

    if not limits.get("allow_option_selling") and option_side_is_sell(args):
        deny("Selling options is disabled for this bot (limits.allow_option_selling = false).")

    # `type` on a real order is the order type (limit, market), not call or put.
    option_type = str(option_meta_from_args(args).get("type") or "")
    allowed_types = [str(t).lower() for t in limits.get("allowed_option_types") or []]
    if option_type and allowed_types and option_type not in allowed_types:
        deny(f"Option type {option_type} not allowed; permitted: {', '.join(allowed_types)}")

    contracts = _float(args.get("quantity") or args.get("contracts"))
    max_contracts = _float(limits.get("max_option_contracts"))
    if max_contracts and contracts > max_contracts:
        deny(f"{contracts:g} contracts exceeds max {max_contracts:g}")

    notional = option_notional(args)
    max_notional = _float(limits.get("max_option_notional_usd"))
    if notional is None and max_notional:
        deny("Option order cost is unknown. Use a limit order with a price.")
    if notional is not None and max_notional and notional > max_notional:
        deny(f"Option notional ${notional:.2f} exceeds max ${max_notional:.2f}")

    dte = days_to_expiry(args.get("expiration_date") or args.get("expiry"))
    if dte is not None:
        min_dte = int(_float(limits.get("min_days_to_expiry")))
        max_dte = int(_float(limits.get("max_days_to_expiry")))
        if min_dte and dte < min_dte:
            deny(f"Expiry is {dte} days out, below the {min_dte}-day minimum.")
        if max_dte and dte > max_dte:
            deny(f"Expiry is {dte} days out, beyond the {max_dte}-day maximum.")


def check_crypto(args: dict, limits: dict) -> None:
    """Crypto trades 24/7, so the market-hours gate deliberately does not apply."""
    if not limits.get("crypto_enabled"):
        deny("Crypto trading is disabled for this bot (limits.crypto_enabled = false).")

    from src.trading.crypto import crypto_order_notional, pair_allowed

    pair = order_symbol(args, "crypto")
    allowed = limits.get("allowed_crypto_pairs") or []
    if pair and not pair_allowed(pair, allowed):
        listed = ", ".join(allowed) if allowed else "none configured"
        deny(f"Crypto pair {pair} not in allowed pairs: {listed}")

    notional = crypto_order_notional(args)
    max_notional = _float(limits.get("max_crypto_notional_usd"))
    if notional is None and max_notional and str(args.get("side") or "buy").lower() != "sell":
        deny("Order size in dollars is unknown. Use dollar_amount or a limit order.")
    if notional is not None and max_notional and notional > max_notional:
        deny(f"Crypto notional ${notional:.2f} exceeds max ${max_notional:.2f}")


def is_entry(args: dict, asset_class: str) -> bool:
    if asset_class == "option":
        from src.trading.options import option_is_opening

        return option_is_opening(args)
    return str(args.get("side") or "buy").lower() != "sell"


def check_order_spacing(limits: dict) -> None:
    try:
        from src.db.store import Store

        last = Store().get_last_order_time(bot_id=active_bot_id())
        min_gap = int(_float(limits.get("min_seconds_between_orders")))
        if last and min_gap:
            last_dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            delta = (datetime.now(timezone.utc) - last_dt).total_seconds()
            if delta < min_gap:
                deny(f"Min {min_gap}s between orders — wait {int(min_gap - delta)}s.")
    except TradeDecision:
        raise
    except Exception:
        pass


def stale_cycle_reason(run_id: int | None) -> str | None:
    """Why this cycle may no longer send orders, or None. Orders outside a cycle are not aged."""
    if run_id is None:
        return None
    from src.db.store import Store

    run = Store().get_run(run_id)
    if not run:
        return "The cycle placing this order could not be identified."
    started = datetime.fromisoformat(str(run["started_at"]).replace("Z", "+00:00"))
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - started
    if age <= MAX_CYCLE_AGE:
        return None
    return (
        f"This cycle started {int(age.total_seconds() // 60)} minutes ago, so its data is old. "
        "No order was sent. End the cycle; the next one will decide again."
    )


def check_cycle_age() -> None:
    reason = stale_cycle_reason(_CALLER.get()[1])
    if reason:
        deny(reason)


def evaluate_trade(
    tool_name: str,
    args: dict | None = None,
    *,
    bot_id: str | None = None,
    run_id: int | None = None,
    rules_only: bool = False,
) -> TradeDecision:
    """Same rules as the Cursor hook. Does not exit the process.

    `rules_only` applies the order rules without filling a paper order or checking
    the gap between live orders. Paper trading uses it so both modes obey the same limits.
    """
    token = _CALLER.set((bot_id, run_id))
    try:
        return _evaluate_trade(tool_name, args, rules_only)
    finally:
        _CALLER.reset(token)


def _evaluate_trade(tool_name: str, args: dict | None, rules_only: bool) -> TradeDecision:
    from src.trading.mcp_tools import asset_class_for_tool, is_cancel_order_tool, is_order_write_tool

    try:
        if not is_order_write_tool(tool_name):
            allow()
        payload = args or {}
        asset_class = asset_class_for_tool(tool_name)
        app = load_bot_app()
        limits = load_limits()
        bot_class = configured_asset_class(limits)
        if asset_class != bot_class:
            deny(f"This bot trades {bot_class} only; {tool_name} is a {asset_class} order.")
        if not is_cancel_order_tool(tool_name) or "exercise" in tool_name.lower():
            check_cycle_age()
        if app.get("simulation_mode") and not rules_only:
            simulate_order(tool_name, payload, asset_class, limits)
        if is_cancel_order_tool(tool_name) and "exercise" not in tool_name.lower():
            allow()
        start = limits.get("no_buys_before_et")
        if start and asset_class != "crypto" and is_entry(payload, asset_class):
            from src.trading.market_hours import before_buying_opens

            if before_buying_opens(start):
                deny(f"No new buys before {start} New York time. Selling is still allowed.")
        if limits.get("no_buys_before_break") and asset_class != "crypto" and is_entry(payload, asset_class):
            from src.trading.market_hours import before_long_break

            if before_long_break():
                deny("No new buys in the last hour before a weekend or holiday. Selling is still allowed.")
        if asset_class == "option":
            check_option(payload, limits, tool_name)
        elif asset_class == "crypto":
            check_crypto(payload, limits)
        else:
            check_equity(payload, limits)
        # Two stop losses in one cycle must both go through, so only entries are spaced.
        if not rules_only and is_entry(payload, asset_class):
            check_order_spacing(limits)
        allow()
    except TradeDecision as decision:
        return decision
    return TradeDecision("allow", "")


def main() -> None:
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        decision = TradeDecision("deny", "Invalid hook input")
    else:
        tool_name = data.get("tool_name") or data.get("name") or ""
        args = data.get("tool_input") or data.get("arguments") or {}
        decision = evaluate_trade(tool_name, args if isinstance(args, dict) else {})
    if decision.permission == "allow":
        log_hook("hook_allow", {"message": "Trade check passed"})
        print(json.dumps({"permission": "allow"}))
    else:
        log_hook("hook_deny", {"message": decision.message})
        print(json.dumps({
            "permission": "deny",
            "agent_message": decision.message,
            "user_message": decision.message,
        }))
    sys.exit(0)


if __name__ == "__main__":
    main()

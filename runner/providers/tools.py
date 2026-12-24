"""Tool definitions and execution for Claude and Gemini cycles."""

from __future__ import annotations

import json
from typing import Any

from src.trading.allocation import _rules, check_live_order, check_paper_order, record_order_sent, with_session
from src.trading.mcp_tools import is_order_write_tool, is_place_order_tool


def tool_definitions(asset_class: str) -> list[dict[str, Any]]:
    if asset_class == "option":
        order_tools = [
            _order_tool(
                "review_option_order",
                "Review a single-leg option order before placing it.",
                option=True,
            ),
            _order_tool("place_option_order", "Place a single-leg option order.", option=True),
            _order_tool("cancel_option_order", "Cancel an option order.", option=True, cancel=True),
        ]
    elif asset_class == "crypto":
        order_tools = [
            _order_tool("preview_crypto_order", "Preview a crypto order before placing it.", crypto=True),
            _order_tool("place_crypto_order", "Place a crypto order.", crypto=True),
            _order_tool("cancel_crypto_order", "Cancel a crypto order.", crypto=True, cancel=True),
        ]
    else:
        order_tools = [
            _order_tool("review_equity_order", "Review an equity order before placing it."),
            _order_tool("place_equity_order", "Place an equity order."),
            _order_tool("cancel_equity_order", "Cancel an equity order.", cancel=True),
        ]
    return [_log_event_tool(), *order_tools]


def _log_event_tool() -> dict[str, Any]:
    return {
        "name": "log_event",
        "description": "Record the cycle decision. Call exactly once.",
        "properties": {
            "action": {"type": "string", "enum": ["none", "buy", "sell"]},
            "symbols": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
            "portfolio_value": {"type": "number"},
        },
        "required": ["action", "reason"],
    }


def _order_tool(
    name: str,
    description: str,
    *,
    option: bool = False,
    crypto: bool = False,
    cancel: bool = False,
) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "symbol": {"type": "string"},
        "side": {"type": "string", "enum": ["buy", "sell"]},
        "type": {"type": "string", "enum": ["market", "limit"]},
        "quantity": {"type": "number"},
        "dollar_amount": {"type": "number"},
        "limit_price": {"type": "number"},
    }
    if option:
        properties.update(
            {
                "option_type": {"type": "string", "enum": ["call", "put"]},
                "expiration_date": {"type": "string"},
                "strike": {"type": "number"},
                "contracts": {"type": "number"},
            }
        )
    if crypto:
        properties["pair"] = {"type": "string"}
    required = ["symbol"] if not cancel else []
    if not cancel:
        required.append("side")
    return {
        "name": name,
        "description": description,
        "properties": properties,
        "required": required,
    }


def anthropic_tools(asset_class: str) -> list[dict[str, Any]]:
    tools = []
    for tool in tool_definitions(asset_class):
        tools.append(
            {
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": {
                    "type": "object",
                    "properties": tool["properties"],
                    "required": tool["required"],
                },
            }
        )
    return tools


def gemini_tools(asset_class: str) -> list[dict[str, Any]]:
    declarations = []
    for tool in tool_definitions(asset_class):
        declarations.append(
            {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": {
                    "type": "object",
                    "properties": tool["properties"],
                    "required": tool["required"],
                },
            }
        )
    return [{"functionDeclarations": declarations}]


async def execute_tool(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    run_id: int,
    token: str | None,
) -> str:
    from runner.prompts import _apply_log_event_tool, _emit_tool_event
    from src.setup.mcp_client import MCPClient
    from src.trading.trade_history import extract_mcp_data

    args = arguments or {}
    if name == "log_event":
        _apply_log_event_tool(run_id, args)
        return "logged"
    _emit_tool_event(run_id, "tool_call", {"name": name, "input": args})
    if is_order_write_tool(name):
        from src.db.store import Store
        from src.simulation.ledger import is_simulation_mode

        run = Store().get_run(run_id)
        if not run:
            return "Denied: the bot placing this order could not be identified."
        bot_id = str(run["bot_id"])
        if is_simulation_mode(bot_id):
            refusal, args = await check_paper_order(
                name, args, client=MCPClient(token=token), bot_id=bot_id, run_id=run_id
            )
            if refusal:
                return f"Denied: {refusal}"
            decision = _rules().evaluate_trade(name, args, bot_id=bot_id, run_id=run_id)
            return f"Denied: {decision.message}" if decision.permission == "deny" else decision.message
        if not token:
            return "Robinhood is not connected."
        args = with_session(name, args)
        details: dict[str, Any] = {}
        refusal = await check_live_order(
            name, args, client=MCPClient(token=token), bot_id=bot_id, run_id=run_id, details=details
        )
        if refusal:
            return f"Denied: {refusal}"
        if is_place_order_tool(name):
            record_order_sent(run_id, name, details)
    if not token:
        return "Robinhood is not connected."
    result = await MCPClient(token=token).call_tool(name, args)
    parsed = extract_mcp_data(result)
    text = json.dumps(parsed, default=str)
    if len(text) > 8000:
        return text[:8000]
    return text

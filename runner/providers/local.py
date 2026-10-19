"""Onboard Qwen decides buy, sell, or skip. The runner places the checked order."""

from __future__ import annotations

import json
from typing import Any

from runner.providers.qwen_model import model_ready, weight_path
from runner.providers.tools import execute_tool


def _portfolio_from_prompt(prompt: str) -> float:
    import re

    match = re.search(r'"total_value"\s*:\s*(-?\d+(?:\.\d+)?)', prompt)
    if not match:
        return 0
    try:
        return float(match.group(1))
    except ValueError:
        return 0


def _compact_prompt(prompt: str, asset_class: str) -> str:
    body = prompt.strip()
    if len(body) > 12000:
        body = body[:12000]
    extra = ""
    if asset_class == "crypto":
        extra = (
            " technicals_1h.sma_20_1h and technicals_1h.rsi_14 are the indicators. "
            "Use them with the strategy. "
        )
    elif asset_class != "equity":
        extra = (
            " This bot is not an equity bot. Reply with action none unless the context "
            "is a single plain order you can justify. "
        )
    return (
        "Reply with one JSON object and nothing else. "
        'Keys: action ("none", "buy", or "sell"), symbol, quantity, order_type '
        '("market" or "limit"), reason. '
        "Use none when the setup is uncertain. Do not invent a symbol that is not in the context. "
        f"{extra}\n\n{body}"
    )


def _parse_decision(text: str) -> dict[str, Any] | None:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _generate(prompt: str) -> tuple[str, dict[str, int]]:
    try:
        from llama_cpp import Llama
    except ImportError as exc:
        raise RuntimeError(
            "The local model runtime is not installed. Install the local extra: "
            "pip install 'llama-cpp-python'"
        ) from exc
    llm = Llama(model_path=str(weight_path()), n_ctx=8192, verbose=False)
    result = llm.create_chat_completion(
        messages=[
            {
                "role": "system",
                "content": "You are a cautious trading assistant. Output JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.1,
        max_tokens=256,
    )
    choice = (result.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = str(message.get("content") or "")
    usage_raw = result.get("usage") or {}
    usage = {
        "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
        "completion_tokens": int(usage_raw.get("completion_tokens") or 0),
    }
    return text, usage


def _order_args(decision: dict[str, Any], asset_class: str) -> tuple[str, dict[str, Any]]:
    side = str(decision.get("action") or "").lower()
    symbol = str(decision.get("symbol") or decision.get("pair") or "").strip()
    order_type = str(decision.get("order_type") or decision.get("type") or "market").lower()
    if order_type not in ("market", "limit"):
        order_type = "market"
    args: dict[str, Any] = {"symbol": symbol, "side": side, "type": order_type}
    if decision.get("quantity") not in (None, ""):
        args["quantity"] = decision.get("quantity")
    if decision.get("dollar_amount") not in (None, ""):
        args["dollar_amount"] = decision.get("dollar_amount")
    if decision.get("limit_price") not in (None, ""):
        args["limit_price"] = decision.get("limit_price")
    if asset_class == "option":
        tool = "place_option_order"
        if decision.get("contracts") not in (None, ""):
            args["contracts"] = decision.get("contracts")
        if decision.get("option_type"):
            args["option_type"] = decision.get("option_type")
    elif asset_class == "crypto":
        tool = "place_crypto_order"
        args["pair"] = symbol
    else:
        tool = "place_equity_order"
    return tool, args


def _probe() -> str:
    try:
        from llama_cpp import Llama
    except ImportError as exc:
        raise RuntimeError(
            "The local model runtime is not installed. Install the local extra: "
            "pip install 'llama-cpp-python'"
        ) from exc
    llm = Llama(model_path=str(weight_path()), n_ctx=512, verbose=False)
    result = llm.create_chat_completion(
        messages=[{"role": "user", "content": "Reply with the single word ok."}],
        temperature=0.0,
        max_tokens=8,
    )
    choice = (result.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return str(message.get("content") or "").strip()


async def test_model() -> dict[str, Any]:
    """Load the onboard model and ask for a one-word reply."""
    if not model_ready():
        return {"ok": False, "error": "Onboard Qwen model is not downloaded."}
    import asyncio

    try:
        reply = await asyncio.to_thread(_probe)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not reply:
        return {"ok": False, "error": "Qwen returned an empty reply."}
    return {"ok": True, "reply": reply[:80]}


async def run_qwen(
    *,
    prompt: str,
    asset_class: str,
    run_id: int,
    token: str | None,
) -> tuple[str, dict[str, int]]:
    portfolio_value = _portfolio_from_prompt(prompt)
    if not model_ready():
        await execute_tool(
            "log_event",
            {
                "action": "none",
                "symbols": [],
                "reason": "Onboard Qwen model is not downloaded.",
                "portfolio_value": portfolio_value,
            },
            run_id=run_id,
            token=token,
        )
        return "Onboard Qwen model is not downloaded.", {"prompt_tokens": 0, "completion_tokens": 0}

    import asyncio

    compact = _compact_prompt(prompt, asset_class)
    try:
        text, usage = await asyncio.to_thread(_generate, compact)
    except RuntimeError as exc:
        await execute_tool(
            "log_event",
            {
                "action": "none",
                "symbols": [],
                "reason": str(exc),
                "portfolio_value": portfolio_value,
            },
            run_id=run_id,
            token=token,
        )
        return str(exc), {"prompt_tokens": 0, "completion_tokens": 0}
    decision = _parse_decision(text)
    action = str((decision or {}).get("action") or "none").lower()
    reason = str((decision or {}).get("reason") or "No usable decision.")
    symbol = str((decision or {}).get("symbol") or "")
    if decision is None or action not in ("buy", "sell") or not symbol:
        await execute_tool(
            "log_event",
            {
                "action": "none",
                "symbols": [symbol] if symbol else [],
                "reason": reason if decision else "Qwen did not return a trade decision.",
                "portfolio_value": portfolio_value,
            },
            run_id=run_id,
            token=token,
        )
        return reason, usage

    tool, args = _order_args(decision, asset_class)
    review = {
        "place_equity_order": "review_equity_order",
        "place_option_order": "review_option_order",
        "place_crypto_order": "preview_crypto_order",
    }[tool]
    await execute_tool(review, args, run_id=run_id, token=token)
    placed = await execute_tool(tool, args, run_id=run_id, token=token)
    logged = "none" if str(placed).startswith("Denied:") else action
    await execute_tool(
        "log_event",
        {
            "action": logged,
            "symbols": [symbol],
            "reason": f"{reason} {placed}".strip(),
            "portfolio_value": portfolio_value,
        },
        run_id=run_id,
        token=token,
    )
    return f"{action} {symbol}: {placed}", usage

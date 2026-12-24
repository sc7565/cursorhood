"""A second model that reads and comments, and never trades.

Two jobs, both optional per bot:

* a daily brief, written once before the open and read by that day's cycles;
* a review of each new entry, arguing the case against it.

Reviews are recorded only. They do not block or change an order, so the scorecard
can show whether listening to them would have helped.

The model is started with no tools and no MCP servers. It sees the facts in the
prompt and nothing else, and all arithmetic is done here rather than by the model.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

from src.db.store import Store, utc_now
from src.settings.service import SettingsService
from src.trading.market_hours import is_trading_day, opening_time, session_close, to_et

logger = logging.getLogger(__name__)

_BRIEF_LEAD = timedelta(minutes=60)
_BRIEF_ATTEMPTS = 2
_BRIEF_RETRY = timedelta(minutes=15)
# A later review could be coloured by how the trade has already moved.
_REVIEW_WITHIN = timedelta(minutes=30)
_TIMEOUT_SECONDS = 300
STANCES = ("favorable", "neutral", "avoid")

_BRIEF_SYSTEM = """You write a short morning brief for an automated trading bot.
Use only the facts given. You have no news, so never imply that you do, and say when a
fact that matters is missing. Do not give price predictions or tell the bot to buy.

`market`: two or three plain sentences on the overall market from the index and
volatility figures.
`symbols`: one entry for every symbol given, with a `note` of at most 25 words naming
the one or two facts that matter most today, and a `stance`:
- avoid: a specific reason not to open a new position today, such as earnings within
  three days or a severe, continuing fall. A stock merely being down is not enough.
- favorable: several facts agree and none stands out against it.
- neutral: everything else. This should be the most common stance."""

_REVIEW_SYSTEM = """You review one trade that another model has just made. Make the
strongest honest case against it using only the facts given, then decide.

- object: the trade breaks its own strategy, the facts contradict the stated reason, or
  a specific risk in the next few days clearly outweighs the reason for it.
- allow: none of those is true. Every trade carries risk, so general caution is not a
  reason to object.

Judge the trade, not the wording of its reason: a rule the reason leaves out is broken
only if the facts show it was broken.

`case_against`: at most 60 words, naming the facts it rests on. Give it either way."""

_BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "market": {"type": "string"},
        "symbols": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "stance": {"type": "string", "enum": list(STANCES)},
                    "note": {"type": "string"},
                },
                "required": ["symbol", "stance", "note"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["market", "symbols"],
    "additionalProperties": False,
}
_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["allow", "object"]},
        "case_against": {"type": "string"},
    },
    "required": ["verdict", "case_against"],
    "additionalProperties": False,
}


# ------------------------------------------------------------------- the model


def _ask(prompt: str, *, system: str, schema: dict[str, Any], model: str, api_key: str) -> dict[str, Any]:
    """One question, one JSON answer. Blocking: call from a worker thread."""
    from cursor_sdk import Agent, AgentOptions, LocalAgentOptions

    from runner.cursor_agent import _track_cursor_run_finished, _track_cursor_run_started

    _track_cursor_run_started()
    try:
        # An empty folder, so there is no project for it to read either.
        with tempfile.TemporaryDirectory(prefix="cursorhood-advisor-") as folder:
            options = AgentOptions(
                model=model,
                api_key=api_key,
                name="cursorhood-advisor",
                local=LocalAgentOptions(cwd=folder),
                tools=[],
            )
            with Agent.create(options) as agent:
                # Custom system prompts are not enabled on every Cursor account, so the
                # instructions go at the top of the message.
                run = agent.send(f"{system}\n\n---\n\n{prompt}", {"output_schema": schema})
                for _ in run.messages():
                    pass
                result = run.wait()
        if getattr(result, "status", "") != "finished":
            detail = getattr(result, "error_message", None) or getattr(result, "status", "unknown")
            raise RuntimeError(f"advisor run failed: {detail}")
        usage = getattr(result, "usage", None)
        if usage is not None:
            logger.info("Advisor used %s input and %s output tokens on %s", usage.input_tokens, usage.output_tokens, model)
        structured = getattr(result, "structured_output", None)
        if isinstance(structured, dict):
            return structured
        return _parse_json(str(getattr(result, "result", "") or ""))
    finally:
        _track_cursor_run_finished()


def _parse_json(text: str) -> dict[str, Any]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("the advisor did not return JSON")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("the advisor did not return a JSON object")
    return data


async def _ask_async(bot_id: str, prompt: str, *, system: str, schema: dict[str, Any]) -> tuple[dict[str, Any], str]:
    settings = SettingsService(bot_id)
    api_key = settings.get_cursor_api_key()
    if not api_key:
        raise RuntimeError("no Cursor API key is configured")
    model = settings.read_bot_app().advisor_model
    answer = await asyncio.wait_for(
        asyncio.to_thread(_ask, prompt, system=system, schema=schema, model=model, api_key=api_key),
        timeout=_TIMEOUT_SECONDS,
    )
    return answer, model


# ------------------------------------------------------------------- the facts


def price_facts(closes: list[float]) -> dict[str, float]:
    """Returns, volatility and drawdown from finished daily closes, oldest first."""
    facts: dict[str, float] = {}
    for sessions in (5, 20):
        if len(closes) > sessions:
            facts[f"return_{sessions}d_pct"] = round((closes[-1] / closes[-1 - sessions] - 1) * 100, 2)
    if len(closes) > 20:
        moves = [math.log(b / a) for a, b in zip(closes[-21:-1], closes[-20:])]
        facts["volatility_20d_annual_pct"] = round(statistics.stdev(moves) * math.sqrt(252) * 100, 1)
        facts["vs_20d_average_pct"] = round((closes[-1] / statistics.fmean(closes[-20:]) - 1) * 100, 2)
    if closes:
        facts["below_recent_high_pct"] = round((1 - closes[-1] / max(closes)) * 100, 2)
    return facts


def _rows(payload: Any, key: str) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get(key) if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


async def gather_facts(symbols: list[str]) -> dict[str, Any]:
    """Facts for the prompt. A source that fails is left out, not guessed."""
    from src.setup.mcp_client import MCPClient, _slim_equity_quotes
    from src.stats.portfolio import _quote_prices
    from src.trading.historical_bars import completed_bars, fetch_daily_bars
    from src.trading.research import compact_fundamentals_by_symbol
    from src.trading.rh_market_data import fetch_fundamentals
    from src.trading.trade_history import extract_mcp_data

    client = MCPClient()

    async def tool(name: str, args: dict[str, Any]) -> Any:
        result = await client.call_tool(name, args)
        return extract_mcp_data(result) if result.get("ok") else None

    wanted = list(dict.fromkeys([*symbols, "SPY", "QQQ"]))
    bars = (await fetch_daily_bars(wanted, max_bars=60, yahoo_range="3mo")).get("symbols") or {}
    quotes = _quote_prices(_slim_equity_quotes(await tool("get_equity_quotes", {"symbols": wanted})))
    ratings = {r.get("symbol"): r.get("ratings") for r in _rows(await tool("get_equity_analyst_ratings", {"symbols": symbols}), "results")}
    earnings: dict[str, str] = {}
    for row in _rows(await tool("get_earnings_calendar", {"symbols": symbols, "days": 30}), "results"):
        report = row.get("report") if isinstance(row.get("report"), dict) else {}
        when = report.get("date") or row.get("report_date") or row.get("date")
        if row.get("symbol") and when:
            earnings.setdefault(str(row["symbol"]).upper(), str(when)[:10])
    fundamentals: dict[str, Any] = {}
    for start in range(0, len(symbols), 10):
        fundamentals.update(compact_fundamentals_by_symbol(await fetch_fundamentals(symbols[start : start + 10])))
    index = _rows(await tool("get_index_quotes", {"symbols": ["VIX"]}), "quotes")

    def describe(symbol: str) -> dict[str, Any]:
        done = completed_bars((bars.get(symbol) or {}).get("bars") or [], daily=True)
        closes = [float(b["close"]) for b in done if b.get("close")]
        quote = quotes.get(symbol) or {}
        row: dict[str, Any] = {k: quote[k] for k in ("last_price", "day_change_pct") if quote.get(k) is not None}
        row.update(price_facts(closes))
        return row

    out: dict[str, Any] = {
        "market": {"SPY": describe("SPY"), "QQQ": describe("QQQ")},
        "symbols": {},
        "earnings_note": "next_earnings is listed only when a report is scheduled within 30 days",
    }
    if index and index[0].get("value"):
        out["market"]["VIX"] = index[0]["value"]
    for symbol in symbols:
        row = describe(symbol)
        if symbol in earnings:
            row["next_earnings"] = earnings[symbol]
        if fundamentals.get(symbol):
            row["fundamentals"] = {k: v for k, v in fundamentals[symbol].items() if k not in ("description", "symbol")}
        rating = ratings.get(symbol)
        if isinstance(rating, dict):
            row["analysts"] = {
                k: rating[k]
                for k in ("num_buy_ratings", "num_hold_ratings", "num_sell_ratings", "mean_price_target")
                if rating.get(k) is not None
            }
        out["symbols"][symbol] = row
    return out


# ------------------------------------------------------------------- the brief


def read_brief(bot_id: str, day: str | None = None) -> dict[str, Any] | None:
    """Today's brief, in New York time. An older one is never returned as current."""
    day = day or to_et(datetime.now(timezone.utc)).date().isoformat()
    with Store().connect() as conn:
        row = conn.execute(
            "SELECT * FROM daily_briefs WHERE bot_id = ? AND day = ?", (bot_id, day)
        ).fetchone()
    return {**json.loads(row["content_json"]), "day": row["day"], "model": row["model"], "created_at": row["created_at"]} if row else None


def clean_brief(answer: dict[str, Any], symbols: list[str]) -> dict[str, Any]:
    """Keep only symbols that were asked about, with a known stance."""
    kept: dict[str, dict[str, str]] = {}
    for row in answer.get("symbols") or []:
        symbol = str((row or {}).get("symbol") or "").upper()
        if symbol in symbols and row.get("stance") in STANCES:
            kept[symbol] = {"stance": row["stance"], "note": str(row.get("note") or "")[:240]}
    if not kept:
        raise ValueError("the brief covered none of the bot's symbols")
    return {"market": str(answer.get("market") or "")[:800], "symbols": kept}


async def bot_symbols(bot_id: str) -> list[str]:
    from src.trading.watchlists import resolve_symbols

    limits = SettingsService(bot_id).read_limits()
    symbols, _ = await resolve_symbols(
        source=limits.symbol_source,
        ref=limits.symbol_source_ref,
        static_symbols=list(limits.allowed_symbols or []),
        limit=limits.symbol_source_limit,
        asset_class=limits.asset_class,
    )
    return [str(s).upper() for s in symbols]


async def write_brief(bot_id: str) -> dict[str, Any]:
    symbols = await bot_symbols(bot_id)
    if not symbols:
        raise ValueError("the bot has no symbols")
    today = to_et(datetime.now(timezone.utc)).date().isoformat()
    facts = await gather_facts(symbols)
    kind = SettingsService(bot_id).read_limits().asset_class
    prompt = f"Date: {today}. The bot trades {kind}s.\n\nFacts:\n{json.dumps(facts, separators=(',', ':'))}"
    answer, model = await _ask_async(bot_id, prompt, system=_BRIEF_SYSTEM, schema=_BRIEF_SCHEMA)
    content = clean_brief(answer, symbols)
    with Store().connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO daily_briefs (bot_id, day, model, content_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (bot_id, today, model, json.dumps(content), utc_now()),
        )
    return content


async def write_brief_if_due(bot_id: str, now: datetime | None = None) -> bool:
    """Write today's brief once, from an hour before the bot starts until the close."""
    now = now or datetime.now(timezone.utc)
    et = to_et(now)
    app = SettingsService(bot_id).read_bot_app()
    if not app.daily_brief or not is_trading_day(et.date()):
        return False
    limits = SettingsService(bot_id).read_limits()
    starts = datetime.combine(et.date(), opening_time(limits.early_start_et, limits.asset_class), tzinfo=et.tzinfo)
    if et < starts - _BRIEF_LEAD or et >= session_close(et.date()):
        return False
    day = et.date().isoformat()
    if read_brief(bot_id, day):
        return False
    store = Store()
    tried = json.loads(store.get_bot_state(bot_id, "brief_attempts") or "{}")
    if tried.get("day") != day:
        tried = {"day": day, "count": 0}
    if tried["count"] >= _BRIEF_ATTEMPTS:
        return False
    if tried.get("at") and now - datetime.fromisoformat(tried["at"]) < _BRIEF_RETRY:
        return False
    tried.update(count=tried["count"] + 1, at=now.isoformat())
    store.set_bot_state(bot_id, "brief_attempts", json.dumps(tried))
    try:
        await write_brief(bot_id)
        logger.info("Daily brief written for bot %s", bot_id)
        return True
    except Exception as exc:
        logger.warning("Daily brief failed for bot %s (attempt %s): %s", bot_id, tried["count"], exc)
        return False


def brief_for_prompt(bot_id: str) -> dict[str, Any] | None:
    if not SettingsService(bot_id).read_bot_app().daily_brief:
        return None
    brief = read_brief(bot_id)
    if not brief:
        return None
    return {
        "market": brief["market"],
        "symbols": brief["symbols"],
        "note": (
            "Written this morning, before today's trading. Background only: it cannot justify a buy "
            "the strategy does not support. Do not open a new position in a symbol marked avoid. "
            "It never delays an exit."
        ),
    }


# ------------------------------------------------------------------ the review


async def review_new_trades(bot_id: str, now: datetime | None = None) -> int:
    """Review entries made in the last few minutes. Returns how many were reviewed."""
    settings = SettingsService(bot_id)
    if not settings.read_bot_app().trade_review:
        return 0
    now = now or datetime.now(timezone.utc)
    store = Store()
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM trade_scores
            WHERE bot_id = ? AND side = 'buy' AND review_verdict IS NULL AND ts >= ?
            """,
            (bot_id, (now - _REVIEW_WITHIN).isoformat()),
        ).fetchall()
    done = 0
    for row in rows:
        try:
            await _review(store, settings, dict(row))
            done += 1
        except Exception as exc:
            logger.warning("Review failed for bot %s trade %s: %s", bot_id, row["id"], exc)
    return done


async def hourly_signals(symbol: str) -> dict[str, Any]:
    from runner.prompts import _technicals_for_prompt
    from src.trading.historical_bars import fetch_hourly_bars

    bars = await fetch_hourly_bars([symbol])
    return _technicals_for_prompt(bars, {"rsi", "rsi_14"}).get(symbol) or {}


async def _review(store: Store, settings: SettingsService, row: dict[str, Any]) -> None:
    symbol = row["symbol"]
    facts = await gather_facts([symbol])
    facts["hourly_signals_the_bot_used"] = await hourly_signals(symbol)
    trade = {k: row[k] for k in ("ts", "asset_class", "symbol", "contract", "qty", "price", "notional", "reason") if row[k]}
    prompt = (
        f"Strategy the bot must follow:\n{settings.read_strategy().strip()}\n\n"
        f"Trade just made (a buy):\n{json.dumps(trade)}\n\n"
        f"Facts now:\n{json.dumps(facts, separators=(',', ':'))}"
    )
    answer, model = await _ask_async(settings.bot_id, prompt, system=_REVIEW_SYSTEM, schema=_REVIEW_SCHEMA)
    if answer.get("verdict") not in ("allow", "object"):
        raise ValueError("the review had no verdict")
    with store.connect() as conn:
        conn.execute(
            "UPDATE trade_scores SET review_verdict = ?, review_text = ?, review_model = ? WHERE id = ?",
            (answer["verdict"], str(answer.get("case_against") or "")[:600], model, row["id"]),
        )

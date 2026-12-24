"""Trade scorecard: what each trade said, and how it turned out.

Every entry is compared with SPY over the five sessions after it. That measures
whether the pick was better than simply holding the market, which a profit figure
alone does not. Closed trades also carry their realized profit or loss.

The approach follows TradingAgents (Tauric Research, Apache-2.0): enter at the first
close after the decision, wait for the whole window, and never score on a price that
is not final. This is a separate implementation, not a copy of their code.

Options are scored on the underlying's direction, not the premium: a call is right if
the underlying beats SPY, a put if it lags. Their realized result shows the rest.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from src.db.store import Store
from src.trading.market_hours import session_close
from src.trading.options import option_is_closing, option_meta_from_args

logger = logging.getLogger(__name__)

BENCHMARK = "SPY"
SESSIONS = 5
# Below this many scored trades a hit rate is mostly luck.
MIN_SAMPLE = 20
_RETRY_HOURS = 6
_GIVE_UP_DAYS = 45
# Closing prices can still be corrected just after the bell.
_FINAL_AFTER = timedelta(minutes=30)
_REASON_CHARS = 500


def _parse_ts(value: Any) -> datetime:
    ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------- recording


def _reason_for(store: Store, run_id: int | None) -> str:
    if run_id is None:
        return ""
    for event in store.get_events(run_id):
        payload = event.get("payload")
        if event.get("type") == "status_log" and isinstance(payload, dict) and payload.get("reason"):
            return str(payload["reason"])[:_REASON_CHARS]
    return ""


def _model_for(bot_id: str) -> str:
    from src.settings.service import SettingsService

    app = SettingsService(bot_id).read_bot_app()
    return app.cursor_model if app.model_provider == "cursor" else app.provider_model or app.model_provider


def _contract(meta: dict[str, Any]) -> str | None:
    if not meta.get("expiry") or meta.get("strike") is None:
        return None
    return f"{str(meta['expiry'])[:10]} ${float(meta['strike']):g} {meta.get('type') or ''}".strip()


def _insert(store: Store, row: dict[str, Any]) -> None:
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    with store.connect() as conn:
        conn.execute(f"INSERT OR IGNORE INTO trade_scores ({columns}) VALUES ({marks})", tuple(row.values()))


def _known_keys(store: Store, bot_id: str) -> set[str]:
    with store.connect() as conn:
        rows = conn.execute("SELECT trade_key FROM trade_scores WHERE bot_id = ?", (bot_id,)).fetchall()
    return {row[0] for row in rows}


def record_trades(bot_id: str) -> None:
    """Add trades not seen before. Safe to call after every cycle."""
    from src.simulation.ledger import get_ledger

    store = Store()
    known = _known_keys(store, bot_id)
    ledger = get_ledger(bot_id)
    orders = {o.get("id"): o for o in ledger.get("orders") or [] if isinstance(o, dict)}
    for trade in ledger.get("trades") or []:
        key = f"paper:{trade.get('order_id')}:{trade.get('ts')}"
        if key in known:
            continue
        order = orders.get(trade.get("order_id")) or {}
        meta = order.get("meta") or {}
        buying = str(trade.get("action")) == "buy"
        _insert(
            store,
            {
                "bot_id": bot_id,
                "trade_key": key,
                "run_id": order.get("run_id"),
                "ts": trade.get("ts"),
                "mode": "paper",
                "asset_class": trade.get("asset_class"),
                "symbol": trade.get("symbol"),
                "contract": _contract(meta),
                "side": "buy" if buying else "sell",
                "qty": trade.get("qty"),
                "price": trade.get("price"),
                "notional": trade.get("notional"),
                "direction": (-1 if meta.get("type") == "put" else 1) if buying else 0,
                "reason": _reason_for(store, order.get("run_id")),
                "model": _model_for(bot_id),
                "realized_pnl": None if buying else trade.get("realized_pnl"),
                "state": "pending" if buying else "closed",
            },
        )
    _record_live(store, bot_id, known)


def _record_live(store: Store, bot_id: str, known: set[str]) -> None:
    """Live orders are recorded when sent. A sent order may not have filled."""
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT e.id, e.ts, e.run_id, e.payload_json FROM agent_events e
            JOIN agent_runs r ON r.id = e.run_id
            WHERE r.bot_id = ? AND e.type = 'order_sent' ORDER BY e.id
            """,
            (bot_id,),
        ).fetchall()
    for row in rows:
        key = f"live:{row['id']}"
        payload = json.loads(row["payload_json"]) or {}
        order = payload.get("input") or {}
        is_option = "option" in str(payload.get("name") or "")
        symbol = str(order.get("symbol") or "").upper()
        if key in known or not symbol:
            continue
        buying = not option_is_closing(order) if is_option else str(order.get("side") or "buy").lower() == "buy"
        qty, price = _num(order.get("quantity")), _num(order.get("price") or order.get("limit_price"))
        notional = _num(order.get("dollar_amount"))
        if notional is None and qty and price:
            notional = round(qty * price * (100 if is_option else 1), 2)
        _insert(
            store,
            {
                "bot_id": bot_id,
                "trade_key": key,
                "run_id": row["run_id"],
                "ts": row["ts"],
                "mode": "live",
                "asset_class": "option" if is_option else "equity",
                "symbol": symbol,
                "contract": _contract(option_meta_from_args(order)) if is_option else None,
                "side": "buy" if buying else "sell",
                "qty": qty,
                "price": price,
                "notional": notional,
                "direction": (-1 if order.get("option_type") == "put" else 1) if buying else 0,
                "reason": _reason_for(store, row["run_id"]),
                "model": _model_for(bot_id),
                "state": "pending" if buying else "closed",
            },
        )


# --------------------------------------------------------------------- scoring


def score_entry(
    ts: datetime,
    direction: int,
    closes: dict[date, float],
    benchmark: dict[date, float],
    now: datetime,
    sessions: int = SESSIONS,
) -> dict[str, Any] | None:
    """Result over the window, or None while it is incomplete or a close is missing."""
    calendar = [d for d in sorted(benchmark) if session_close(d) > ts and session_close(d) + _FINAL_AFTER <= now]
    if len(calendar) < sessions + 1:
        return None
    first, last = calendar[0], calendar[sessions]
    if first not in closes or last not in closes:
        return None
    own = closes[last] / closes[first] - 1
    market = benchmark[last] / benchmark[first] - 1
    return {
        "entry_date": first.isoformat(),
        "exit_date": last.isoformat(),
        "return_pct": round(own * 100, 3),
        "spy_pct": round(market * 100, 3),
        "edge_pct": round((own - market) * direction * 100, 3),
    }


def _closes(entry: dict[str, Any], now: datetime) -> dict[date, float]:
    from src.trading.historical_bars import completed_bars

    out: dict[date, float] = {}
    for bar in completed_bars(entry.get("bars") or [], daily=True, now=now):
        close = _num(bar.get("close"))
        if close and close > 0:
            out[date.fromisoformat(str(bar["time"])[:10])] = close
    return out


async def score_due(bot_id: str, now: datetime | None = None) -> int:
    """Score entries whose window has passed. Returns how many were settled."""
    now = now or datetime.now(timezone.utc)
    store = Store()
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, ts, symbol, direction FROM trade_scores
            WHERE bot_id = ? AND state = 'pending' AND asset_class != 'crypto'
              AND ts <= ? AND (checked_at IS NULL OR checked_at <= ?)
            """,
            (
                bot_id,
                (now - timedelta(days=SESSIONS + 1)).isoformat(),
                (now - timedelta(hours=_RETRY_HOURS)).isoformat(),
            ),
        ).fetchall()
    if not rows:
        return 0

    from src.trading.historical_bars import fetch_daily_bars

    symbols = sorted({row["symbol"] for row in rows} | {BENCHMARK})
    payload = await fetch_daily_bars(symbols, max_bars=60, yahoo_range="3mo")
    series = {s: _closes(e, now) for s, e in (payload.get("symbols") or {}).items() if isinstance(e, dict)}
    settled = 0
    for row in rows:
        ts = _parse_ts(row["ts"])
        result = score_entry(ts, row["direction"], series.get(row["symbol"], {}), series.get(BENCHMARK, {}), now)
        fields: dict[str, Any] = {"checked_at": now.isoformat()}
        if result:
            fields.update(result, state="scored")
            settled += 1
        elif now - ts > timedelta(days=_GIVE_UP_DAYS):
            fields["state"] = "unscored"
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with store.connect() as conn:
            conn.execute(f"UPDATE trade_scores SET {assignments} WHERE id = ?", (*fields.values(), row["id"]))
    return settled


async def update_scorecard(bot_id: str) -> None:
    """Record and score after a cycle. A failure here must never affect trading."""
    try:
        record_trades(bot_id)
        await score_due(bot_id)
    except Exception as exc:
        logger.warning("Scorecard update failed for bot %s: %s", bot_id, exc)


# --------------------------------------------------------------------- reading


def todays_briefs() -> list[dict[str, Any]]:
    from runner.advisor import read_brief

    return [
        {**brief, "bot_id": bot["id"], "name": bot["name"]}
        for bot in Store().list_bots()
        if (brief := read_brief(bot["id"]))
    ]


def scorecard(recent: int = 30) -> dict[str, Any]:
    store = Store()
    with store.connect() as conn:
        totals = conn.execute(
            """
            SELECT bot_id, mode,
                   SUM(side = 'buy') AS entries,
                   SUM(state = 'scored') AS scored,
                   SUM(state = 'pending') AS pending,
                   SUM(state = 'scored' AND edge_pct > 0) AS beat_spy,
                   AVG(CASE WHEN state = 'scored' THEN edge_pct END) AS avg_edge_pct,
                   SUM(review_verdict = 'allow') AS allowed,
                   SUM(review_verdict = 'object') AS objected,
                   AVG(CASE WHEN state = 'scored' AND review_verdict = 'allow' THEN edge_pct END) AS allowed_edge_pct,
                   AVG(CASE WHEN state = 'scored' AND review_verdict = 'object' THEN edge_pct END) AS objected_edge_pct,
                   SUM(realized_pnl IS NOT NULL) AS closed,
                   SUM(realized_pnl > 0) AS wins,
                   SUM(realized_pnl) AS realized_pnl
            FROM trade_scores GROUP BY bot_id, mode
            """
        ).fetchall()
        rows = conn.execute("SELECT * FROM trade_scores ORDER BY ts DESC, id DESC LIMIT ?", (recent,)).fetchall()
    names = {b["id"]: b["name"] for b in store.list_bots()}
    summary = []
    for row in totals:
        item = {k: (row[k] or 0) for k in ("entries", "scored", "pending", "beat_spy", "closed", "wins", "allowed", "objected")}
        item.update(
            bot_id=row["bot_id"],
            name=names.get(row["bot_id"], row["bot_id"]),
            mode=row["mode"],
            avg_edge_pct=round(row["avg_edge_pct"], 2) if row["avg_edge_pct"] is not None else None,
            realized_pnl=round(row["realized_pnl"], 2) if row["realized_pnl"] is not None else None,
            allowed_edge_pct=round(row["allowed_edge_pct"], 2) if row["allowed_edge_pct"] is not None else None,
            objected_edge_pct=round(row["objected_edge_pct"], 2) if row["objected_edge_pct"] is not None else None,
            enough_data=item["scored"] >= MIN_SAMPLE,
        )
        summary.append(item)
    return {
        "briefs": todays_briefs(),
        "benchmark": BENCHMARK,
        "sessions": SESSIONS,
        "min_sample": MIN_SAMPLE,
        "summary": summary,
        "trades": [{**dict(row), "name": names.get(row["bot_id"], row["bot_id"])} for row in rows],
    }

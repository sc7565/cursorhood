"""Historical bars via a provider chain: Robinhood, then Yahoo, then Massive.

Robinhood's agentic MCP exposes `get_equity_historicals`, so it is tried first.
Yahoo is the default fallback. Massive is last-resort when a key is configured
and both earlier providers failed. Entries keep the `provider` field so the UI
can show where each symbol's data came from.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from src.http_client import async_client
from src.trading.massive_client import (
    fetch_daily_bars_for_symbol,
    fetch_hourly_bars_for_symbol,
    is_rate_limit_error,
    massive_enabled,
)
from src.trading.massive_rate_limit import get_massive_rate_limiter

logger = logging.getLogger(__name__)

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
BAR_INTERVAL = "1h"
BAR_RANGE = "10d"
DAILY_INTERVAL = "1d"
DAILY_RANGE = "1mo"
SMA_PERIOD = 20
MAX_BARS = 48
MAX_DAILY_BARS = 12


def _robinhood_enabled() -> bool:
    from src.auth.tokens import TokenStore

    try:
        return bool(TokenStore().get_access_token())
    except Exception:
        return False


async def fetch_hourly_bars(
    symbols: list[str],
    *,
    skip_robinhood: bool = False,
    skip_massive: bool = False,
) -> dict[str, Any]:
    """Fetch 1-hour OHLCV bars plus SMA-20 for technical analysis."""
    unique = sorted({s.strip().upper() for s in symbols if s and str(s).strip()})
    limiter = get_massive_rate_limiter()
    if not unique:
        return {"interval": BAR_INTERVAL, "symbols": {}}

    out: dict[str, Any] = {
        "interval": BAR_INTERVAL,
        "symbols": {},
        "provider": _chain_label(),
        "rate_limit": limiter.snapshot(),
    }
    needs_massive_retry: list[str] = []

    for symbol in unique:
        entry = await _hourly_for_symbol(
            symbol,
            skip_robinhood=skip_robinhood,
            skip_massive=skip_massive,
        )
        if (
            entry.get("error")
            and massive_enabled()
            and not skip_massive
            and is_rate_limit_error(str(entry.get("error") or ""))
            and "http 429" not in str(entry.get("error") or "").lower()
        ):
            needs_massive_retry.append(symbol)
        out["symbols"][symbol] = entry

    for symbol in needs_massive_retry:
        logger.info("Waiting for Massive quota to fetch hourly bars for %s", symbol)
        entry = await fetch_hourly_bars_for_symbol(symbol, wait=True)
        if entry.get("error"):
            logger.warning("Massive retry failed for %s: %s", symbol, entry["error"])
            continue
        out["symbols"][symbol] = _with_sma(entry)

    out["rate_limit"] = limiter.snapshot()
    return out


async def fetch_daily_bars(
    symbols: list[str],
    *,
    skip_robinhood: bool = False,
    skip_massive: bool = False,
    max_bars: int | None = None,
    yahoo_range: str | None = None,
) -> dict[str, Any]:
    """Fetch daily OHLCV candles through the same provider chain."""
    unique = sorted({s.strip().upper() for s in symbols if s and str(s).strip()})
    if not unique:
        return {"interval": DAILY_INTERVAL, "symbols": {}}

    limit = max_bars if max_bars is not None else MAX_DAILY_BARS
    yrange = yahoo_range or DAILY_RANGE
    out: dict[str, Any] = {
        "interval": DAILY_INTERVAL,
        "symbols": {},
        "provider": _chain_label(),
    }
    for symbol in unique:
        out["symbols"][symbol] = await _daily_for_symbol(
            symbol,
            skip_robinhood=skip_robinhood,
            skip_massive=skip_massive,
            max_bars=limit,
            yahoo_range=yrange,
        )
    return out


def _chain_label() -> str:
    providers = []
    if _robinhood_enabled():
        providers.append("robinhood")
    providers.append("yahoo")
    if massive_enabled():
        providers.append("massive")
    return "+".join(providers)


async def _hourly_for_symbol(
    symbol: str,
    *,
    skip_robinhood: bool = False,
    skip_massive: bool = False,
) -> dict[str, Any]:
    if _robinhood_enabled() and not skip_robinhood:
        from src.trading.rh_market_data import fetch_bars

        entry = await fetch_bars(symbol, daily=False)
        if not entry.get("error"):
            entry["bars"] = entry["bars"][-MAX_BARS:]
            return await _with_native_indicators(symbol, _with_sma(entry))
        logger.info("Robinhood bars unavailable for %s (%s)", symbol, entry["error"])

    yahoo = await _fetch_yahoo_hourly_bars(symbol)
    if not yahoo.get("error"):
        return yahoo
    logger.info("Yahoo bars unavailable for %s (%s)", symbol, yahoo["error"])

    if massive_enabled() and not skip_massive:
        entry = await fetch_hourly_bars_for_symbol(symbol, wait=False)
        if not entry.get("error"):
            return _with_sma(entry)
        logger.info("Massive bars unavailable for %s (%s)", symbol, entry["error"])
        return entry

    return yahoo


async def _daily_for_symbol(
    symbol: str,
    *,
    skip_robinhood: bool = False,
    skip_massive: bool = False,
    max_bars: int = MAX_DAILY_BARS,
    yahoo_range: str = DAILY_RANGE,
) -> dict[str, Any]:
    if _robinhood_enabled() and not skip_robinhood:
        from src.trading.rh_market_data import fetch_bars

        entry = await fetch_bars(symbol, daily=True)
        if not entry.get("error"):
            entry["bars"] = entry["bars"][-max_bars:]
            return entry
        logger.info("Robinhood daily bars unavailable for %s (%s)", symbol, entry["error"])

    yahoo = await _fetch_yahoo_daily_bars(symbol, max_bars=max_bars, yahoo_range=yahoo_range)
    if not yahoo.get("error"):
        return yahoo
    logger.info("Yahoo daily bars unavailable for %s (%s)", symbol, yahoo["error"])

    if massive_enabled() and not skip_massive:
        entry = await fetch_daily_bars_for_symbol(symbol, wait=False)
        if not entry.get("error"):
            return entry
        logger.info("Massive daily bars unavailable for %s (%s)", symbol, entry["error"])
        return entry

    return yahoo


def _bar_start(bar: dict[str, Any]) -> datetime | None:
    try:
        start = datetime.fromisoformat(str(bar.get("time") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return start if start.tzinfo else start.replace(tzinfo=timezone.utc)


def is_placeholder(bar: dict[str, Any]) -> bool:
    """A flat bar with no volume. Robinhood returns one, at the previous close, for a
    session whose daily bar is not ready yet."""
    prices = {bar.get(k) for k in ("open", "high", "low", "close")}
    return not bar.get("volume") and len(prices) == 1


def completed_bars(
    bars: list[dict[str, Any]],
    *,
    daily: bool = False,
    around_the_clock: bool = False,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Bars whose period is over. A forming bar can still change direction."""
    from src.trading.market_hours import session_close, to_et

    now = now or datetime.now(timezone.utc)
    done: list[dict[str, Any]] = []
    for bar in bars:
        start = _bar_start(bar) if isinstance(bar, dict) else None
        if start is None or is_placeholder(bar):
            continue
        if daily:
            # Daily bars are stamped with their session's date.
            end = start + timedelta(days=1) if around_the_clock else session_close(start.date())
        else:
            end = start + timedelta(hours=1)
            if not around_the_clock:
                # The last bar of a session is cut short by the close.
                close = session_close(to_et(start).date())
                if start < close:
                    end = min(end, close)
        if end <= now:
            done.append(bar)
    return done


def _closes(entry: dict[str, Any]) -> list[float]:
    closes: list[float] = []
    for bar in entry.get("bars") or []:
        if not isinstance(bar, dict) or bar.get("close") is None:
            continue
        try:
            closes.append(float(bar["close"]))
        except (TypeError, ValueError):
            continue
    return closes


def _rsi_14(closes: list[float]) -> float | None:
    """Wilder RSI-14 from closes. Robinhood has no crypto indicator tool."""
    period = 14
    if len(closes) <= period:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gain = sum(delta for delta in deltas[:period] if delta > 0) / period
    loss = sum(-delta for delta in deltas[:period] if delta < 0) / period
    for delta in deltas[period:]:
        gain = (gain * (period - 1) + max(delta, 0.0)) / period
        loss = (loss * (period - 1) + max(-delta, 0.0)) / period
    if loss == 0:
        return 100.0
    rs = gain / loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def _with_sma(entry: dict[str, Any]) -> dict[str, Any]:
    """Compute SMA-20 and RSI-14 locally when the provider does not supply them."""
    closes = _closes(entry)
    if entry.get("sma_20") is None and len(closes) >= SMA_PERIOD:
        entry["sma_20"] = round(sum(closes[-SMA_PERIOD:]) / SMA_PERIOD, 4)
    indicators = entry.get("indicators") if isinstance(entry.get("indicators"), dict) else {}
    if not any(str(key).startswith("rsi") for key in indicators):
        rsi = _rsi_14(closes)
        if rsi is not None:
            indicators = dict(indicators)
            indicators["rsi_14"] = rsi
            entry["indicators"] = indicators
    return entry


async def _with_native_indicators(symbol: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Prefer Robinhood's native indicators; local SMA stays as the fallback."""
    from src.trading.rh_market_data import fetch_technical_indicators

    indicators = await fetch_technical_indicators(symbol)
    if not indicators:
        return entry
    # Merge, so a failed call keeps the locally computed value.
    entry["indicators"] = {**(entry.get("indicators") or {}), **indicators}
    if indicators.get("sma_20") is not None:
        entry["sma_20"] = indicators["sma_20"]
    return entry


def _yahoo_chart_tickers(symbol: str) -> list[str]:
    """Yahoo lists most crypto as ``BTC-USD``; a few only resolve as ``BTCUSD=X``."""
    text = (symbol or "").strip().upper()
    if not text:
        return []
    tickers = [text]
    if "-" in text:
        base, _, quote = text.partition("-")
        if base and quote:
            for extra in (f"{base}{quote}", f"{base}{quote}=X"):
                if extra not in tickers:
                    tickers.append(extra)
    return tickers


async def _fetch_yahoo_daily_bars(
    symbol: str,
    *,
    max_bars: int = MAX_DAILY_BARS,
    yahoo_range: str = DAILY_RANGE,
) -> dict[str, Any]:
    headers = {"User-Agent": "RobinhoodAgenticBot/1.0"}
    last_error = "No daily bars returned"
    try:
        async with async_client(timeout=30) as client:
            for ticker in _yahoo_chart_tickers(symbol):
                response = await client.get(
                    YAHOO_CHART_URL.format(symbol=ticker),
                    params={"interval": DAILY_INTERVAL, "range": yahoo_range},
                    headers=headers,
                )
                if response.status_code >= 400:
                    last_error = f"HTTP {response.status_code}"
                    continue
                bars = _parse_yahoo_chart(response.json())
                if not bars:
                    last_error = "No daily bars returned"
                    continue
                return {
                    "bars": bars[-max_bars:],
                    "bar_count": len(bars),
                    "provider": "yahoo",
                }
        return {"error": last_error, "provider": "yahoo"}
    except Exception as exc:
        logger.warning("Failed to fetch daily bars for %s via Yahoo: %s", symbol, exc)
        return {"error": str(exc), "provider": "yahoo"}


async def _fetch_yahoo_hourly_bars(symbol: str) -> dict[str, Any]:
    headers = {"User-Agent": "RobinhoodAgenticBot/1.0"}
    last_error = "No hourly bars returned"
    try:
        async with async_client(timeout=30) as client:
            for ticker in _yahoo_chart_tickers(symbol):
                response = await client.get(
                    YAHOO_CHART_URL.format(symbol=ticker),
                    params={"interval": BAR_INTERVAL, "range": BAR_RANGE},
                    headers=headers,
                )
                if response.status_code >= 400:
                    last_error = f"HTTP {response.status_code}"
                    continue
                bars = _parse_yahoo_chart(response.json())
                if not bars:
                    last_error = "No hourly bars returned"
                    continue
                return _with_sma(
                    {
                        "bars": bars[-MAX_BARS:],
                        "bar_count": len(bars),
                        "provider": "yahoo",
                    }
                )
        return {"error": last_error, "provider": "yahoo"}
    except Exception as exc:
        logger.warning("Failed to fetch 1h bars for %s via Yahoo: %s", symbol, exc)
        return {"error": str(exc), "provider": "yahoo"}


def _parse_yahoo_chart(payload: dict[str, Any]) -> list[dict[str, Any]]:
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return []
    result = results[0]
    timestamps = result.get("timestamp") or []
    quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    volumes = quotes.get("volume") or []

    bars: list[dict[str, Any]] = []
    for i, ts in enumerate(timestamps):
        close = _num_at(closes, i)
        if close is None:
            continue
        bars.append(
            {
                "time": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
                "open": _num_at(opens, i),
                "high": _num_at(highs, i),
                "low": _num_at(lows, i),
                "close": close,
                "volume": _num_at(volumes, i),
            }
        )
    return bars


def _num_at(values: list[Any], index: int) -> float | None:
    if index >= len(values):
        return None
    value = values[index]
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

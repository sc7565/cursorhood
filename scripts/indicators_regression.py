"""Robinhood indicator parsing. Uses fakes; no network."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.trading import historical_bars, rh_market_data  # noqa: E402


def payload(kind: str, period: int | None, *values: dict) -> dict:
    """The shape Robinhood returns, one indicator per call."""
    series = [{"begins_at": f"2026-12-24T1{i}:00:00Z", **v} for i, v in enumerate(values)]
    block = {"type": kind, "params": {"period": period} if period else {}, "series": series}
    return {"results": [{"symbol": "HL", "interval": "hour", "indicators": [block]}]}


async def main() -> None:
    asked: list[dict] = []
    fail: set[str] = set()

    async def fake_call(tool: str, args: dict | None = None):
        asked.append(args or {})
        kind = args["type"]
        if kind in fail:
            return None
        if kind == "rsi":
            return payload(kind, 14, {"value": 40.0}, {"value": 59.08})
        if kind == "sma":
            return payload(kind, args.get("period", 9), {"value": 11.548})
        return payload(kind, None, {"macd": -0.01, "signal": -0.05, "histogram": 0.04})

    rh_market_data._call = fake_call

    out = await rh_market_data.fetch_technical_indicators("HL")
    assert out == {
        "sma_20": 11.548,
        "rsi_14": 59.08,
        "macd": -0.01,
        "macd_signal": -0.05,
        "macd_histogram": 0.04,
    }, out
    assert next(a for a in asked if a["type"] == "sma")["period"] == 20

    # The research page compacts an already flat result a second time.
    assert rh_market_data.compact_indicators(out)["rsi_14"] == 59.08

    local = {"sma_20": 1.0, "indicators": {"rsi_14": 63.8}}
    entry = await historical_bars._with_native_indicators("HL", dict(local))
    assert entry["indicators"]["rsi_14"] == 59.08 and entry["sma_20"] == 11.548, entry

    fail.add("rsi")
    entry = await historical_bars._with_native_indicators("HL", dict(local))
    assert entry["indicators"]["rsi_14"] == 63.8, entry

    print("indicators regression: ok")


asyncio.run(main())

"""Renew the bots' Robinhood login before it expires.

The login lasts a few days and nothing works without it, including stop losses. The new
one replaces the old only after Robinhood has issued it, so a failed attempt leaves the
current login in place.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from src.auth.tokens import TokenData, TokenStore
from src.db.store import Store
from src.http_client import async_client

logger = logging.getLogger(__name__)

STATE_KEY = "robinhood_renewal"
_TOKEN_URL = "https://api.robinhood.com/oauth2/token/"
# Early enough to leave time for a manual login if renewal fails.
_RENEW_WITHIN = timedelta(hours=60)
# Renewing may end the old login at once, so while bots are busy it waits until this close.
_URGENT = timedelta(hours=3)
_RETRY = timedelta(minutes=30)


def expiry(tokens: TokenData | None) -> datetime | None:
    if not tokens or not tokens.expires_at:
        return None
    try:
        when = datetime.fromisoformat(tokens.expires_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _read_state() -> dict[str, Any]:
    return json.loads(Store().get_state(STATE_KEY) or "{}")


def _save_state(**state: Any) -> None:
    Store().set_state(STATE_KEY, json.dumps(state))


def status() -> dict[str, Any]:
    """For the dashboard: when the login ends, and why the last renewal failed, if it did."""
    when = expiry(TokenStore().load())
    state = _read_state()
    # A failure that belongs to an earlier login is no longer interesting.
    error = state.get("error") if when and state.get("for") == when.isoformat() else None
    return {"robinhood_expires_at": when.isoformat() if when else None, "robinhood_renewal_error": error}


def _busy(now: datetime) -> bool:
    from src.trading.market_hours import is_market_hours, opening_time

    # From the earliest start a bot can have, whatever each one is set to.
    return Store().get_active_run() is not None or is_market_hours(now, opens=opening_time("04:00"))


async def renew_if_due(now: datetime | None = None) -> bool:
    """Renew when the login is near its end. Returns True after a successful renewal."""
    now = now or datetime.now(timezone.utc)
    store = TokenStore()
    tokens = store.load()
    when = expiry(tokens)
    if tokens is None or when is None or not tokens.refresh_token or when - now > _RENEW_WITHIN:
        return False
    if when - now > _URGENT and _busy(now):
        return False
    state = _read_state()
    if state.get("for") == when.isoformat():
        if state.get("final") or now - datetime.fromisoformat(state["at"]) < _RETRY:
            return False

    from src.setup.oauth import OAuthFlow

    client = OAuthFlow()._load_client()
    form = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token, "client_id": client["client_id"]}
    if client.get("client_secret"):
        form["client_secret"] = client["client_secret"]
    note = {"for": when.isoformat(), "at": now.isoformat()}
    try:
        async with async_client(timeout=30) as http:
            response = await http.post(_TOKEN_URL, data=form)
        data = response.json() if response.status_code < 400 else {}
    except Exception as exc:
        # The reply may be lost or unreadable, so the type is logged but never the content.
        _save_state(**note, error=f"Robinhood could not be reached ({type(exc).__name__}).")
        logger.warning("Robinhood login renewal failed: %s", type(exc).__name__)
        return False
    if not data.get("access_token") or not data.get("expires_in"):
        # 400 and 401 mean the login can no longer be renewed. Only a new sign-in helps.
        final = response.status_code in (400, 401)
        _save_state(**note, final=final, error=f"Robinhood refused the renewal (HTTP {response.status_code}).")
        logger.warning("Robinhood login renewal refused: HTTP %s", response.status_code)
        return False
    renewed = TokenData(
        access_token=data["access_token"],
        # Robinhood may or may not issue a new refresh token.
        refresh_token=data.get("refresh_token") or tokens.refresh_token,
        expires_at=(now + timedelta(seconds=int(data["expires_in"]))).isoformat(),
        token_type=data.get("token_type", "Bearer"),
    )
    current = store.load()
    if current and current.access_token != tokens.access_token:
        # The customer signed in again meanwhile. That login wins.
        return False
    store.save(renewed)
    _save_state()
    logger.info("Robinhood login renewed until %s", renewed.expires_at)
    return True

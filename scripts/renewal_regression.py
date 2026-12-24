"""Robinhood login renewal, with a fake login store and a fake server.

Run: python scripts/renewal_regression.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db.store import Store

_TMP = tempfile.TemporaryDirectory()
Store.__init__.__defaults__ = (Path(_TMP.name) / "bot.db",)

from src.auth.tokens import TokenData
from src.setup import renewal

logging.disable(logging.CRITICAL)
FAILURES: list[str] = []
SUNDAY = datetime(2026, 12, 27, 17, 0, tzinfo=timezone.utc)
MONDAY_10AM = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)


def check(label: str, actual, expected) -> None:
    ok = actual == expected
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {actual!r}" + ("" if ok else f" (expected {expected!r})"))
    if not ok:
        FAILURES.append(label)


class FakeStore:
    """Stands in for the keychain, so the real login is never read or changed."""

    held: TokenData | None = None

    def load(self):
        return FakeStore.held

    def save(self, tokens):
        FakeStore.held = tokens


class Reply:
    def __init__(self, code: int, body: dict) -> None:
        self.status_code, self.body = code, body

    def json(self):
        return self.body


class Http:
    reply: Reply | Exception = Reply(200, {})
    asked: list[dict] = []
    during = None

    def __init__(self, **_) -> None: ...
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def post(self, url, data):
        Http.asked.append(data)
        if Http.during:
            Http.during()
        if isinstance(Http.reply, Exception):
            raise Http.reply
        return Http.reply


def login(hours: float, now: datetime, token: str = "old") -> None:
    FakeStore.held = TokenData(token, "refresh-1", (now + timedelta(hours=hours)).isoformat())
    Http.asked, Http.during = [], None


async def main() -> int:
    renewal.TokenStore, renewal.async_client = FakeStore, Http
    good = Reply(200, {"access_token": "new", "refresh_token": "refresh-2", "expires_in": 475200})

    Http.reply = good
    login(100, SUNDAY)
    check("not due yet", (await renewal.renew_if_due(SUNDAY), len(Http.asked)), (False, 0))
    login(47, SUNDAY)
    check("renews on the weekend", await renewal.renew_if_due(SUNDAY), True)
    check("new login saved", (FakeStore.held.access_token, FakeStore.held.refresh_token), ("new", "refresh-2"))
    check("sent the refresh token", Http.asked[0]["refresh_token"], "refresh-1")
    check("not renewed twice", await renewal.renew_if_due(SUNDAY), False)
    login(25, MONDAY_10AM)
    check("waits during trading", (await renewal.renew_if_due(MONDAY_10AM), len(Http.asked)), (False, 0))
    login(2, MONDAY_10AM)
    check("does not wait when nearly expired", await renewal.renew_if_due(MONDAY_10AM), True)
    Http.reply = Reply(200, {"access_token": "new", "expires_in": 1000})
    login(47, SUNDAY)
    await renewal.renew_if_due(SUNDAY)
    check("keeps the refresh token if none is sent", FakeStore.held.refresh_token, "refresh-1")

    Http.reply = ConnectionError("down")
    login(47, SUNDAY)
    check("offline", (await renewal.renew_if_due(SUNDAY), FakeStore.held.access_token), (False, "old"))
    check("problem is shown", "could not be reached" in renewal.status()["robinhood_renewal_error"], True)
    await renewal.renew_if_due(SUNDAY + timedelta(minutes=5))
    check("waits before retrying", len(Http.asked), 1)
    Http.reply = good
    check("recovers", await renewal.renew_if_due(SUNDAY + timedelta(minutes=31)), True)
    check("problem is cleared", renewal.status()["robinhood_renewal_error"], None)
    Http.reply = Reply(400, {"error": "invalid_grant"})
    login(46, SUNDAY)
    await renewal.renew_if_due(SUNDAY)
    await renewal.renew_if_due(SUNDAY + timedelta(hours=2))
    check("a refusal is final", (len(Http.asked), FakeStore.held.access_token), (1, "old"))
    login(45, SUNDAY)
    Http.reply = good
    check("a new sign-in starts fresh", await renewal.renew_if_due(SUNDAY), True)
    Http.reply = Reply(200, {"unexpected": True})
    login(44, SUNDAY)
    check("odd reply changes nothing", (await renewal.renew_if_due(SUNDAY), FakeStore.held.access_token), (False, "old"))
    Http.reply = good
    login(43, SUNDAY)
    Http.during = lambda: FakeStore().save(TokenData("signed-in", "r", (SUNDAY + timedelta(hours=130)).isoformat()))
    await renewal.renew_if_due(SUNDAY)
    check("a sign-in during renewal wins", FakeStore.held.access_token, "signed-in")

    print(f"\n{len(FAILURES)} failure(s)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    _TMP.cleanup()
    sys.exit(code)

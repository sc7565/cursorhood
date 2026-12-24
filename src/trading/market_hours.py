from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PRE_MARKET = time(7, 0)
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)


@lru_cache(maxsize=1)
def get_et_tz() -> ZoneInfo:
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(
            "Timezone data for America/New_York is unavailable. "
            "Install the tzdata package: pip install tzdata"
        ) from exc


def to_et(dt: datetime) -> datetime:
    et = get_et_tz()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=et)
    return dt.astimezone(et)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


@lru_cache(maxsize=8)
def market_holidays(year: int) -> frozenset[date]:
    """Full-day NYSE closures from the exchange's standing rules.

    One-off closures, such as a national day of mourning, are not known here.
    """

    def observed(day: date) -> date:
        if day.weekday() == 5:
            return day - timedelta(days=1)
        return day + timedelta(days=1) if day.weekday() == 6 else day

    last_monday_may = date(year, 5, 31)
    last_monday_may -= timedelta(days=last_monday_may.weekday())
    days = {
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _easter(year) - timedelta(days=2),  # Good Friday
        last_monday_may,  # Memorial Day
        observed(date(year, 6, 19)),
        observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        observed(date(year, 12, 25)),
    }
    # A Saturday New Year's Day is not moved back into the old year.
    if date(year, 1, 1).weekday() != 5:
        days.add(observed(date(year, 1, 1)))
    return frozenset(days)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in market_holidays(day.year)


def market_close_on(day: date) -> time:
    """Regular close: 13:00 ET on July 3, the day after Thanksgiving and December 24."""
    after_thanksgiving = _nth_weekday(day.year, 11, 3, 4) + timedelta(days=1)
    if (day.month, day.day) in ((7, 3), (12, 24)) or day == after_thanksgiving:
        return EARLY_CLOSE
    return MARKET_CLOSE


def session_close(day: date) -> datetime:
    return datetime.combine(day, market_close_on(day), tzinfo=get_et_tz())


def before_buying_opens(not_before: str | None, dt: datetime | None = None) -> bool:
    """A trading day, earlier than the time a bot may start opening positions."""
    dt = to_et(dt or datetime.now(get_et_tz()))
    return bool(not_before) and is_trading_day(dt.date()) and dt.time() < time.fromisoformat(not_before)


def before_long_break(dt: datetime | None = None, *, within: timedelta = timedelta(hours=1)) -> bool:
    """The last hour before the market is shut for a full day or more: weekends and holidays."""
    dt = to_et(dt or datetime.now(get_et_tz()))
    day = dt.date()
    if not is_trading_day(day) or is_trading_day(day + timedelta(days=1)):
        return False
    return dt >= session_close(day) - within


def opening_time(early_start: str | None, asset_class: str = "equity") -> time:
    """When a bot's day starts. Only stocks can trade before the regular open."""
    if early_start and asset_class == "equity":
        return min(time.fromisoformat(early_start), MARKET_OPEN)
    return MARKET_OPEN


def is_market_hours(dt: datetime | None = None, *, opens: time = MARKET_OPEN) -> bool:
    dt = to_et(dt or datetime.now(get_et_tz()))
    return is_trading_day(dt.date()) and opens <= dt.time() < market_close_on(dt.date())


def order_session(dt: datetime | None = None) -> str:
    """Robinhood's `market_hours` value for a stock order sent now."""
    dt = to_et(dt or datetime.now(get_et_tz()))
    if is_market_hours(dt) or not is_trading_day(dt.date()):
        return "regular_hours"
    return "all_day_hours" if dt.time() < PRE_MARKET else "extended_hours"


def next_market_open(after: datetime | None = None, *, opens: time = MARKET_OPEN) -> datetime:
    """Earliest regular market open on or after `after` when outside market hours."""
    after = to_et(after or datetime.now(get_et_tz()))
    if is_market_hours(after, opens=opens):
        return after

    day: date = after.date()
    for _ in range(366):
        if is_trading_day(day):
            open_dt = datetime.combine(day, opens, tzinfo=get_et_tz())
            if open_dt > after:
                return open_dt
            if day == after.date() and after.time() < opens:
                return open_dt
        day += timedelta(days=1)
    raise RuntimeError("Could not find next market open")


def seconds_until_next_wake(
    interval: int,
    market_hours_only: bool,
    now: datetime | None = None,
    *,
    trades_24_7: bool = False,
    opens: time = MARKET_OPEN,
) -> float:
    """Seconds until the next cycle. Crypto-enabled bots never sleep to the open."""
    now = now or datetime.now(timezone.utc)
    now_et = to_et(now)
    if not market_hours_only or trades_24_7:
        return float(interval)
    if not is_market_hours(now_et, opens=opens):
        nmo = next_market_open(now_et, opens=opens)
        return max(1.0, (nmo - now_et).total_seconds())
    close_today = session_close(now_et.date())
    until_close = (close_today - now_et).total_seconds()
    return min(float(interval), max(1.0, until_close))


def compute_next_scheduled_run(
    *,
    interval: int,
    market_hours_only: bool,
    active: bool,
    now: datetime | None = None,
    trades_24_7: bool = False,
    opens: time = MARKET_OPEN,
) -> datetime | None:
    if not active:
        return None
    now = now or datetime.now(timezone.utc)
    secs = seconds_until_next_wake(interval, market_hours_only, now, trades_24_7=trades_24_7, opens=opens)
    return now + timedelta(seconds=secs)

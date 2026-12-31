"""NYSE regular trading hours, worked out from the exchange's own holiday rules.

No network and no yearly list to keep up. Unscheduled closures (a national day of
mourning, a storm) are not covered.
"""
from datetime import date, datetime, timedelta, timezone

OPEN_MIN, CLOSE_MIN, EARLY_CLOSE_MIN = 9 * 60 + 30, 16 * 60, 13 * 60


def _nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year):
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _observed(day):
    """Saturday holidays move to Friday, Sunday ones to Monday."""
    return day + timedelta(days={5: -1, 6: 1}.get(day.weekday(), 0))


def holidays(year):
    new_year = date(year, 1, 1)
    return {
        # A Saturday New Year's Day is not made up: Dec 31 is a normal session.
        new_year + timedelta(days=1) if new_year.weekday() == 6 else new_year,
        _nth_weekday(year, 1, 0, 3),                    # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),                    # Presidents' Day
        _easter(year) - timedelta(days=2),              # Good Friday
        _nth_weekday(year, 6, 0, 1) - timedelta(days=7),   # Memorial Day
        _observed(date(year, 6, 19)),                   # Juneteenth
        _observed(date(year, 7, 4)),                    # Independence Day
        _nth_weekday(year, 9, 0, 1),                    # Labor Day
        _nth_weekday(year, 11, 3, 4),                   # Thanksgiving
        _observed(date(year, 12, 25)),                  # Christmas
    }


def is_trading_day(day):
    return day.weekday() < 5 and day not in holidays(day.year)


def close_minute(day):
    """Minutes after midnight ET when the regular session ends on a trading day."""
    early = {date(day.year, 7, 3), date(day.year, 12, 24),
             _nth_weekday(day.year, 11, 3, 4) + timedelta(days=1)}
    return EARLY_CLOSE_MIN if day in early else CLOSE_MIN


def to_eastern(when_utc):
    try:
        from zoneinfo import ZoneInfo
        return when_utc.astimezone(ZoneInfo('America/New_York'))
    except Exception:
        # No tz database (rare; the Actions runner has one). Work out US daylight
        # time from its rule: second Sunday of March to first Sunday of November.
        start = datetime.combine(_nth_weekday(when_utc.year, 3, 6, 2), datetime.min.time(),
                                 timezone.utc) + timedelta(hours=7)
        end = datetime.combine(_nth_weekday(when_utc.year, 11, 6, 1), datetime.min.time(),
                               timezone.utc) + timedelta(hours=6)
        return when_utc.astimezone(timezone(timedelta(hours=-4 if start <= when_utc < end else -5)))


def session_at(when_utc):
    """'pre', 'open', 'after', or 'closed' (weekend or holiday) at a UTC time."""
    et = to_eastern(when_utc)
    if not is_trading_day(et.date()):
        return 'closed'
    mins = et.hour * 60 + et.minute
    if mins < OPEN_MIN:
        return 'pre'
    return 'open' if mins < close_minute(et.date()) else 'after'

"""Recurring U.S. promotion dates, using actual holiday dates."""

from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from functools import lru_cache


ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class HolidayWindow:
    theme: str
    day: date
    start: date
    end: date


def _weekday(year, month, weekday, occurrence):
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (occurrence - 1))


def _easter(year):
    """Return Gregorian Easter via the Meeus/Jones/Butcher computus."""
    golden_number = year % 19
    century, year_in_century = divmod(year, 100)
    leap_centuries, extra_centuries = divmod(century, 4)
    moon_correction = (century - (century + 8) // 25 + 1) // 3
    moon_offset = (19 * golden_number + century - leap_centuries - moon_correction + 15) % 30
    leap_years, extra_years = divmod(year_in_century, 4)
    weekday_offset = (32 + 2 * extra_centuries + 2 * leap_years - moon_offset - extra_years) % 7
    correction = (golden_number + 11 * moon_offset + 22 * weekday_offset) // 451
    month, day_index = divmod(moon_offset + weekday_offset - 7 * correction + 114, 31)
    return date(year, month, day_index + 1)


def holiday_windows(year):
    """Return the recurring holiday windows before resolving overlaps."""
    may_end = date(year, 5, 31)
    thanksgiving = _weekday(year, 11, 3, 4)
    days = {
        "new-year": date(year, 1, 1),
        "mlk": _weekday(year, 1, 0, 3),
        "valentines": date(year, 2, 14),
        "presidents-day": _weekday(year, 2, 0, 3),
        "st-patricks": date(year, 3, 17),
        "easter": _easter(year),
        "memorial-day": may_end - timedelta(days=may_end.weekday()),
        "juneteenth": date(year, 6, 19),
        "independence-day": date(year, 7, 4),
        "labor-day": _weekday(year, 9, 0, 1),
        "columbus-day": _weekday(year, 10, 0, 2),
        "halloween": date(year, 10, 31),
        "veterans-day": date(year, 11, 11),
        "thanksgiving": thanksgiving,
        "black-friday": thanksgiving + ONE_DAY,
        "cyber-monday": thanksgiving + timedelta(days=4),
        "christmas": date(year, 12, 25),
    }
    special_windows = {"christmas": (7, 2), "new-year": (4, 4)}
    windows = []
    for theme, day in days.items():
        before, after = special_windows.get(theme, (3, 3))
        safe_before = min(before, (day - date.min).days)
        windows.append(HolidayWindow(
            theme=theme,
            day=day,
            start=day - timedelta(days=safe_before),
            end=day + timedelta(days=after),
        ))
    return tuple(windows)


def _priority(window, today):
    # On an overlap the closest holiday wins. Prefer the upcoming day on ties.
    return abs((window.day - today).days), window.day < today


@lru_cache(maxsize=4)
def _calendar(year):
    dates = {}
    for calendar_year in range(max(year - 1, 1), min(year + 1, 9999) + 1):
        for window in holiday_windows(calendar_year):
            for offset in range((window.end - window.start).days + 1):
                today = window.start + timedelta(days=offset)
                current = dates.get(today)
                if current is None or _priority(window, today) < _priority(current, today):
                    dates[today] = window

    # Collapse consecutive dates into the effective windows shown in Admin.
    spans = []
    for today, window in sorted(dates.items()):
        if spans:
            previous = spans[-1]
            if previous.theme == window.theme and today - previous.end == ONE_DAY:
                spans[-1] = replace(previous, end=today)
                continue
        spans.append(replace(window, start=today, end=today))
    return tuple(spans)


def promotion_schedule(today):
    """Return the effective active and next offers for a U.S. calendar date."""
    active = upcoming = None
    for window in _calendar(today.year):
        if window.start > today:
            upcoming = asdict(window)
            break
        if window.end >= today:
            active = asdict(window)
    return {"active": active, "upcoming": upcoming}

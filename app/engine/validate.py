"""Date rules for a re-attempt, in India time. All arithmetic is here, in code, never in a model.

Rules from the brief and the TMS: today to 3 days ahead, never a Sunday, slots morning /
afternoon / evening. A slot today that has already passed is treated as not available.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from app.engine.types import ParsedTurn

IST = timezone(timedelta(hours=5, minutes=30))
WINDOW_DAYS = 3
# Hour (24 h, IST) after which a slot can no longer be booked for the same day.
SLOT_CUTOFF = {"morning": 11, "afternoon": 15, "evening": 19}


def now_ist(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(IST)


def slot_from_hour(hour: int) -> str:
    if hour < 12:
        return "morning"
    if hour < 17:            # 12:00 to 16:59; "4 baje" is still afternoon
        return "afternoon"
    return "evening"


def resolve_date(parsed: ParsedTurn, today: date) -> Optional[date]:
    """Turn what the customer said (offset, weekday or day of month) into a calendar date."""
    if parsed.day_offset is not None:
        return today + timedelta(days=parsed.day_offset)
    if parsed.weekday is not None:
        ahead = (parsed.weekday - today.weekday()) % 7
        return today + timedelta(days=ahead or 7)   # "Monday" said on a Monday means next Monday
    if parsed.day_of_month is not None:
        for month_shift in (0, 1):
            year = today.year + (today.month - 1 + month_shift) // 12
            month = (today.month - 1 + month_shift) % 12 + 1
            try:
                candidate = date(year, month, parsed.day_of_month)
            except ValueError:
                continue
            if candidate >= today:
                return candidate
    return None


def date_problem(d: date, slot: str, now: datetime) -> str:
    """'' if bookable, else one of: past, out_of_window, sunday, slot_passed."""
    today = now.date()
    if d < today:
        return "past"
    if d > today + timedelta(days=WINDOW_DAYS):
        return "out_of_window"
    if d.weekday() == 6:
        return "sunday"
    if d == today and now.hour >= SLOT_CUTOFF.get(slot, 24):
        return "slot_passed"
    return ""


def next_valid_date(wanted: date, slot: str, now: datetime) -> Optional[date]:
    """The first bookable day on or after `wanted`; if none is left in the window, the last bookable day."""
    today = now.date()
    days = [today + timedelta(days=i) for i in range(WINDOW_DAYS + 1)]
    ok = [d for d in days if not date_problem(d, slot, now)]
    if not ok:
        return None
    for d in ok:
        if d >= wanted:
            return d
    return ok[-1]

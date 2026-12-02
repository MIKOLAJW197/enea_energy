"""Billing window date math (no Home Assistant imports)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta


def same_day_in_year(anchor: date, year: int) -> date:
    """``anchor``'s month/day in ``year`` (29 Feb → 28 Feb in non-leap years)."""
    day = min(anchor.day, monthrange(year, anchor.month)[1])
    return date(year, anchor.month, day)


def period_end(start: date) -> date:
    """Last day of the billing window: start → start + 1 year − 1 day."""
    return same_day_in_year(start, start.year + 1) - timedelta(days=1)


def current_period_start(anchor: date, today: date) -> date:
    """Latest yearly occurrence of ``anchor``'s month/day that is not after ``today``.

    A past anchor rolls forward once its yearly window has elapsed; a future
    anchor rolls back to the window that contains ``today``.
    """
    start = same_day_in_year(anchor, today.year)
    if start > today:
        start = same_day_in_year(anchor, today.year - 1)
    return start

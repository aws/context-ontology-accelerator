# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Time ranges and grains for metric reads.

A range is half-open, [start, end), with each boundary a local midnight in the metric's
declared IANA timezone. A midnight that falls in a DST gap resolves to the first valid instant
after it; one that falls in an overlap resolves to the earlier instant. Relative
periods resolve against the request's reference instant to calendar quarters. Pure
logic: no I/O, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from coa_common.time_range import local_midnight, relative_dates, wall_instant
from coa_common.time_range import parse_date as _parse_date
from coa_common.time_range import zone as zone

from coa_serve.tier1.metric_types import ComposeRefusal, RefusalReason, TimeRange

GRAIN_FORMATS = {
    "DAY": "YYYY-MM-DD",
    "WEEK": 'IYYY-"W"IW',
    "MONTH": "YYYY-MM",
    "QUARTER": 'YYYY-"Q"Q',
    "YEAR": "YYYY",
}


@dataclass(frozen=True)
class ResolvedRange:
    """A range as local dates, as UTC instants, and as the local ISO instants reported back."""

    start_date: date
    end_date: date
    start: datetime
    end: datetime
    reported: tuple[str, str]


def _refuse(reason: RefusalReason, detail: str) -> ComposeRefusal:
    return ComposeRefusal(reason, detail)


def wall_bound(instant: datetime, tz: ZoneInfo) -> datetime:
    """The first wall time in ``tz`` (to the second) whose instant is at or after ``instant``.

    Wall instants never decrease, so ``value >= wall_bound(b)`` holds exactly when the stored
    value's instant is at or after ``b``. Inside an overlap's second pass that is the overlap
    end; at a gap end it is the gap start. No engine's DST rule is involved.
    """
    lo = instant.astimezone(tz).replace(tzinfo=None, microsecond=0) - timedelta(days=1)
    hi = lo + timedelta(days=2)
    while hi - lo > timedelta(seconds=1):
        mid = lo + timedelta(seconds=(hi - lo).total_seconds() // 2)
        if wall_instant(mid, tz) >= instant:
            hi = mid
        else:
            lo = mid
    return hi


def _relative(time_range: TimeRange, tz: ZoneInfo) -> tuple[date, date] | ComposeRefusal:
    result = relative_dates(time_range.period, time_range.base_period, time_range.reference, tz)
    if result == "invalid_reference":
        return _refuse(RefusalReason.INVALID_TIME_RANGE, "a relative period needs a reference instant with an offset")
    if result == "unsupported_period":
        return _refuse(RefusalReason.INVALID_TIME_RANGE, f"period {time_range.period!r} is not served")
    return result


def _contradiction(time_range: TimeRange) -> str | None:
    """Why the range mixes an absolute and a relative form, or None when it is one of them."""
    absolute = time_range.start is not None or time_range.end is not None
    relative = time_range.period is not None or time_range.reference is not None or time_range.base_period is not None
    if absolute and relative:
        return "a range is either {start, end} or {period, reference}, not both"
    if time_range.base_period is not None and time_range.period != "same_period_last_year":
        return "basePeriod applies to same_period_last_year only"
    return None


def _dates(time_range: TimeRange, tz: ZoneInfo) -> tuple[date, date] | ComposeRefusal:
    if time_range.calendar is not None:
        return _refuse(RefusalReason.UNDECLARED_CALENDAR, f"calendar {time_range.calendar!r} is not declared")
    contradiction = _contradiction(time_range)
    if contradiction is not None:
        return _refuse(RefusalReason.INVALID_TIME_RANGE, contradiction)
    if time_range.period is not None:
        return _relative(time_range, tz)
    start, end = _parse_date(time_range.start), _parse_date(time_range.end)
    if start is None or end is None or start >= end:
        return _refuse(RefusalReason.INVALID_TIME_RANGE, "a range is [start, end) of two dates, start before end")
    return start, end


def resolve(time_range: TimeRange, tz: ZoneInfo) -> ResolvedRange | ComposeRefusal:
    """Resolve a caller's range in ``tz`` to local dates, UTC instants and the reported local range."""
    try:
        dates = _dates(time_range, tz)
        if isinstance(dates, ComposeRefusal):
            return dates
        start, end = local_midnight(dates[0], tz), local_midnight(dates[1], tz)
    except (OverflowError, ValueError):
        return _refuse(RefusalReason.INVALID_TIME_RANGE, "the range falls outside the representable dates")
    reported = (start.astimezone(tz).isoformat(), end.astimezone(tz).isoformat())
    return ResolvedRange(dates[0], dates[1], start, end, reported)

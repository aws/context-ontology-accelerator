# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pure calendar and timezone calculations shared by SQL and graph metric reads."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
RelativeFailure = Literal["invalid_reference", "unsupported_period"]


def zone(name: object) -> ZoneInfo | None:
    """An IANA zone: UTC or Area/Location, excluding host-specific timezone trees and SQL quotes."""
    if (
        not isinstance(name, str)
        or "'" in name
        or (name != "UTC" and "/" not in name)
        or name.startswith(("posix/", "right/"))
    ):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def wall_instant(naive: datetime, tz: ZoneInfo) -> datetime:
    """The earlier UTC instant in an overlap, or the first valid instant after a gap."""
    earlier = naive.replace(tzinfo=tz, fold=0).astimezone(UTC)
    if earlier.astimezone(tz).replace(tzinfo=None) == naive:
        return earlier
    lo, hi = naive.replace(tzinfo=tz, fold=1).astimezone(UTC), earlier
    while hi - lo > timedelta(seconds=1):
        mid = lo + (hi - lo) / 2
        if mid.astimezone(tz).replace(tzinfo=None) >= naive:
            hi = mid
        else:
            lo = mid
    return hi.replace(microsecond=0)


def local_midnight(day: date, tz: ZoneInfo) -> datetime:
    """The UTC instant of local midnight, with the shared gap and overlap rule."""
    return wall_instant(datetime(day.year, day.month, day.day), tz)


def parse_date(text: str | None) -> date | None:
    """A YYYY-MM-DD calendar date, or None."""
    if text is None or not _DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def quarter_start(day: date) -> date:
    """The first day of the day's calendar quarter."""
    return date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)


def shift_months(day: date, months: int) -> date:
    """The first day of the month ``months`` after the day's month."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def relative_dates(
    period: str | None, base_period: str | None, reference_text: str | None, tz: ZoneInfo
) -> tuple[date, date] | RelativeFailure:
    """Resolve a relative range, leaving refusal types and wording to each caller."""
    try:
        reference = datetime.fromisoformat(reference_text or "")
    except ValueError:
        reference = None
    if reference is None or reference.tzinfo is None:
        return "invalid_reference"
    current = quarter_start(reference.astimezone(tz).date())
    last = (shift_months(current, -3), current)
    if period == "last_quarter" and base_period is None:
        return last
    if period == "same_period_last_year" and base_period == "last_quarter":
        return last[0].replace(year=last[0].year - 1), last[1].replace(year=last[1].year - 1)
    return "unsupported_period"

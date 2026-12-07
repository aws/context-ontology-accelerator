# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The golden-compat suite masks today's date as the code stamps it: in UTC, whatever the host's time zone."""

from __future__ import annotations

import datetime
import time
from collections.abc import Iterator

import pytest

from .golden_compat import normalised

pytestmark = pytest.mark.unit


@pytest.fixture()
def zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_utc_stamp_of_today_is_masked_in_every_time_zone(monkeypatch: pytest.MonkeyPatch, zone: None) -> None:
    """Kiritimati (UTC+14) or UTC-12 sits on another date than UTC at every hour of the day."""
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for name in ("Pacific/Kiritimati", "Etc/GMT+12"):
        monkeypatch.setenv("TZ", name)
        time.tzset()
        assert normalised({"createdAt": stamp}) == {"createdAt": "<today>"}, name

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``Field.time_queryable``: a time field answers time queries only when its values carry a zone."""

from __future__ import annotations

import pytest
from coa_common.governed_model.datasets import Dimension, Field

pytestmark = pytest.mark.unit


def _field(datatype: str, dimension: Dimension | None) -> Field:
    return Field(name="order_date", datatype=datatype, dimension=dimension)


def test_a_field_with_no_dimension_is_not_time_queryable() -> None:
    assert _field("dateTime", None).time_queryable is False


def test_a_non_time_dimension_is_not_time_queryable() -> None:
    assert _field("dateTime", Dimension(is_time=False)).time_queryable is False


def test_a_naive_local_time_without_a_zone_is_not_time_queryable() -> None:
    assert _field("dateTime", Dimension(is_time=True)).time_queryable is False


def test_a_timestamp_with_offset_is_time_queryable() -> None:
    assert _field("dateTimeStamp", Dimension(is_time=True)).time_queryable is True


def test_a_local_time_with_a_declared_zone_is_time_queryable() -> None:
    assert _field("dateTime", Dimension(is_time=True, stored_timezone="America/Denver")).time_queryable is True

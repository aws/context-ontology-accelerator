# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""For SQL sources, a source's trusted ``max_rows`` bounds its members reads.

It is read only from main's registered item (configuration ``maxRows``), an integer from 1 to 100000; absent is the
documented default of 1000. Anything else (a boolean, a string, a float, 0, 100001, null) is ``invalid_type`` at
source admission, so the source is not usable.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.sources import DEFAULT_MAX_ROWS, MAX_ROWS, source_from_record

pytestmark = pytest.mark.unit


def _item(**configuration: Any) -> dict[str, Any]:
    return {
        "sourceId": "src-1",
        "sourceSubType": "JDBC_DATABASE",
        "queryEngine": "JDBC",
        "configuration": json.dumps({"engine": "postgresql", **configuration}),
    }


@pytest.mark.parametrize("rows", [1, 250, 100000])
def test_a_declared_max_rows_is_the_source_bound(rows: int) -> None:
    assert source_from_record(_item(maxRows=rows)).max_rows == rows


def test_an_absent_max_rows_is_the_documented_default() -> None:
    assert (source_from_record(_item()).max_rows, DEFAULT_MAX_ROWS, MAX_ROWS) == (1000, 1000, 100000)


@pytest.mark.parametrize("rows", [True, False, "10", 10.0, 0, 100001, -1, None])
def test_any_other_max_rows_makes_the_source_unusable(rows: Any) -> None:
    with pytest.raises(refusals.ModelError) as refused:
        source_from_record(_item(maxRows=rows))
    assert refused.value.code == "invalid_type"

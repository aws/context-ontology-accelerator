# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""FILTER parentheses nest at most ``MAX_FILTER_DEPTH`` deep, the FILTER's own
included. Deeper is refused by name, never a RecursionError (which the validate route answered as a 503).
"""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sparql_text import MAX_FILTER_DEPTH, parse_sparql

pytestmark = pytest.mark.unit

S = "https://example.test/affinity/schema/"


def _tree(text: str) -> dict:
    return parse_sparql(text, member_variable="member", parameters={"minScore"})


def _refusal(text: str) -> ModelError:
    with pytest.raises(ModelError) as raised:
        _tree(text)
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX
    return raised.value


def _nested(depth: int) -> str:
    return f"?member <{S}score> ?s .\nFILTER {'(' * depth}?s > ?minScore{')' * depth}"


def test_parentheses_nested_to_the_limit_are_accepted() -> None:
    assert MAX_FILTER_DEPTH == 32
    assert _tree(_nested(MAX_FILTER_DEPTH))["filters"] == [{"var": "s", "op": "GT", "value": {"param": "minScore"}}]


@pytest.mark.parametrize("depth", [MAX_FILTER_DEPTH + 1, 5000])
def test_parentheses_nested_deeper_are_refused_by_name_not_a_crash(depth: int) -> None:
    message = str(_refusal(_nested(depth)))
    assert f"parentheses nested more than {MAX_FILTER_DEPTH} deep" in message
    assert "line 2" in message

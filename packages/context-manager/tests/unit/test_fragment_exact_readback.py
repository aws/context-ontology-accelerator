# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stored fragment's exact default survives readback into the composed SQL."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_serve.tier1 import metric_types
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import ComposeOk, Condition, Read, ResolvedCall, fragment_from_json

pytestmark = pytest.mark.unit


def test_stored_numeric_default_composes_exactly() -> None:
    raw = (
        '{"member_key": "m.id", "filters": [{"column": "m.score", "op": "gte", "param": "t"}],'
        ' "parameters": [{"name": "t", "type": "number", "default": 6.0000000000000000001}]}'
    )
    loaded = fragment_from_json("scored", "members", raw)
    assert loaded is not None
    space, metric = loaded
    composed = compose(ResolvedCall(space=space, conditions=(Condition(metric),), read=Read.MEMBERS))
    assert isinstance(composed, ComposeOk), composed
    assert ">= CAST('6.0000000000000000001' AS DECIMAL(20, 19))" in composed.sql  # typed for Athena (ATH-1)


def test_a_stored_fragment_that_does_not_parse_is_skipped_with_a_warning(monkeypatch) -> None:
    logger = MagicMock()
    monkeypatch.setattr(metric_types, "logger", logger, raising=False)

    assert fragment_from_json("listens_to", "members", '{"member_key": "m.id", "filters": [{"op": "nope"}]}') is None

    logger.warning.assert_called_once()
    event, fields = logger.warning.call_args.args[0], logger.warning.call_args.kwargs
    assert event == "fragment_spec_parse_failed"
    assert fields["name"] == "listens_to" and fields["error"] == "ValueError"

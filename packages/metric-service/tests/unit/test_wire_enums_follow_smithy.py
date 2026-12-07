# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The wire spellings are the Smithy model's, read from its source.

The Smithy source under ``models/`` is canonical, not the gitignored generated model. The shared parser's wire map
must equal the ``EvaluateSegmentLogic`` enum values and the documented polarity values. A generated model that lags
the source must not turn a valid call into an untyped 400, nor an invalid one into anything but the typed refusal.
"""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest
from coa_common import filter_options, segment_options
from coa_control_plane_server.models.evaluate_metrics_request_content import (  # type: ignore[import-untyped]
    EvaluateMetricsRequestContent,
)
from coa_control_plane_server.models.evaluate_segment import EvaluateSegment  # type: ignore[import-untyped]
from coa_metrics.api import evaluate_metrics  # type: ignore[import-untyped]
from pydantic import Field, create_model

from .test_evaluate_metrics_handler import CALL, _governed
from .test_evaluate_metrics_segment_logic import _segments, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SMITHY = (Path(__file__).resolve().parents[4] / "models/src/main/smithy/metric-service.smithy").read_text()


def _enum_values(name: str) -> set[str]:
    body = re.search(rf"enum {name} \{{(.*?)\n\}}", SMITHY, re.S)
    assert body is not None, name
    return set(re.findall(r'^\s+[A-Z_]+ = "([^"]+)"', body.group(1), re.M))


def test_the_wire_segment_logic_is_the_smithy_enum() -> None:
    assert _enum_values("EvaluateSegmentLogic") == {"AND", "OR"} == set(segment_options._LOGIC["wire"])


def test_the_filter_operators_are_the_smithy_enum() -> None:
    """The filter contract: the shared filter reading's operators are EvaluateFilterOperator's values."""
    assert _enum_values("EvaluateFilterOperator") == set(filter_options.OPERATORS)
    assert set(filter_options._LEGACY_OPS) == _enum_values("EvaluateFilterOp")


@pytest.mark.parametrize("op", sorted(_enum_values("EvaluateFilterOp")))
def test_the_legacy_op_takes_exactly_the_smithy_values(op: str) -> None:
    """The public legacy op is EvaluateFilterOp's values, case-sensitive; EQ is no op."""
    fields = {"d.n": _NumberField()}
    legacy = {"legacy_ops": "smithy"}
    assert filter_options.validate([{"field": "d.n", "op": op, "value": 1}], fields, **legacy) is None
    refusal = filter_options.validate([{"field": "d.n", "op": op.upper(), "value": 1}], fields, **legacy)
    assert refusal is not None and refusal.code == "not_in_enum"


@pytest.mark.parametrize("op", sorted(_enum_values("EvaluateFilterOp")))
def test_without_the_argument_the_legacy_op_is_strict_and_the_seam_must_opt_in(op: str) -> None:
    """Validate's default is the public reading, so dropping legacy_ops cannot let EQ through;
    a seam that still reads EQ..LTE passes legacy_ops="seam" itself."""
    fields = {"d.n": _NumberField()}
    refusal = filter_options.validate([{"field": "d.n", "op": op.upper(), "value": 1}], fields)
    assert refusal is not None and refusal.code == "not_in_enum"
    with pytest.raises(filter_options.FilterError):
        filter_options.read_filter({"field": "d.n", "op": op.upper(), "value": 1})
    assert filter_options.validate([{"field": "d.n", "op": op.upper(), "value": 1}], fields, legacy_ops="seam") is None


class _NumberField:
    name, datatype, filterable, allowed_values = "n", "decimal", True, ()


def test_the_wire_polarity_is_the_documented_smithy_values() -> None:
    doc = re.search(r"((?:\s*///.*\n)+)\s*polarity: String", SMITHY)
    assert doc is not None
    assert set(re.findall(r"`(include|exclude)`", doc.group(1))) == set(segment_options._POLARITY["wire"])


class _StaleLogic(StrEnum):  # a generated model from before 8de021a
    AND = "and"
    OR = "or"


STALE = create_model(
    "StaleEvaluateMetricsRequestContent",
    __base__=EvaluateMetricsRequestContent,
    segment_logic=(_StaleLogic | None, Field(default=None, alias="segmentLogic")),
)


@pytest.mark.parametrize(("logic", "outcome"), [("AND", "ok"), ("OR", "ok"), ("and", "not_in_enum")])
def test_a_stale_generated_model_cannot_untype_the_answer(logic: str, outcome: str) -> None:
    _governed()
    with patch.object(evaluate_metrics, "EvaluateMetricsRequestContent", STALE):
        status, body, _, _ = _sql({**CALL, "segments": _segments(2), "segmentLogic": logic})
    observed: dict[str, Any] = {"status": status, "outcome": body.get("code", body.get("status"))}
    assert observed == {"status": 200, "outcome": outcome}, body


STALE_SEGMENT = create_model(  # a generated model whose polarity is an enum of the seam spelling
    "StaleEvaluateSegment", __base__=EvaluateSegment, polarity=(Literal["INCLUDE", "EXCLUDE"] | None, None)
)
STALE_POLARITY = create_model(
    "StalePolarityRequestContent",
    __base__=EvaluateMetricsRequestContent,
    segments=(list[STALE_SEGMENT] | None, None),
)


@pytest.mark.parametrize(
    ("value", "outcome"), [("exclude", "ok"), ("include", "ok"), ("EXCLUDE", "not_in_enum"), ("maybe", "not_in_enum")]
)
def test_a_stale_generated_polarity_cannot_untype_the_answer(value: str, outcome: str) -> None:
    """The shared parser alone judges polarity, as it does segmentLogic."""
    _governed()
    call = {**CALL, "segments": [{"segment": "real"}, {"segment": "real", "polarity": value}]}
    with patch.object(evaluate_metrics, "EvaluateMetricsRequestContent", STALE_POLARITY):
        status, body, _, _ = _sql(call)
    observed: dict[str, Any] = {"status": status, "outcome": body.get("code", body.get("status"))}
    assert observed == {"status": 200, "outcome": outcome}, body

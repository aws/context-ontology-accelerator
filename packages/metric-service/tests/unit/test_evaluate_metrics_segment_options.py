# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the handler, segmentLogic and polarity are typed refusals, read by the shared parser.

On the wire (``AND``/``OR`` as on every layer, polarity ``include``/``exclude``): absent or null is
the default; a non-string is ``invalid_type``; any other string, compared case-sensitively, is ``not_in_enum``. Both are
refusals with 0 executions before either seam, after the namespace resolves and the segment cap is checked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, declare_member
from .test_evaluate_metrics_handler import CALL, PG_ITEM, _governed, _Sources
from .test_evaluate_metrics_segment_logic import _event, _graph, _segments, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _refused(status: int, body: dict[str, Any], code: str) -> None:
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (200, "refused", code, 0)


@pytest.mark.parametrize(
    ("logic", "code"),
    [
        (5, "invalid_type"),
        (True, "invalid_type"),
        (["or"], "invalid_type"),
        ({"logic": "OR"}, "invalid_type"),
        ([], "invalid_type"),
        ("and", "not_in_enum"),
        ("or", "not_in_enum"),
        ("Or", "not_in_enum"),
        ("xor", "not_in_enum"),
        ("", "not_in_enum"),
    ],
)
def test_an_unreadable_segment_logic_is_a_typed_refusal(logic: object, code: str) -> None:
    _governed()
    call = {**CALL, "segments": _segments(2), "segmentLogic": logic}
    status, body, executor, seen = _sql(call)
    _refused(status, body, code)
    assert executor.calls == [] and seen == []


def test_a_null_segment_logic_is_and() -> None:
    _governed()
    status, body, _, seen = _sql({**CALL, "segments": _segments(2), "segmentLogic": None})
    assert (status, body["status"], len(seen)) == (200, "ok", 1)
    assert seen[0].get("segmentLogic") is None


@pytest.mark.parametrize(("value", "code"), [(5, "invalid_type"), ("EXCLUDE", "not_in_enum"), ("maybe", "not_in_enum")])
def test_an_unreadable_polarity_is_a_typed_refusal(value: object, code: str) -> None:
    _governed()
    call = {**CALL, "segments": [{"segment": "real"}, {"segment": "real", "polarity": value}]}
    status, body, executor, seen = _sql(call)
    _refused(status, body, code)
    assert executor.calls == [] and seen == []


def test_a_null_polarity_is_include() -> None:
    _governed()
    status, body, _, seen = _sql({**CALL, "segments": [{"segment": "real", "polarity": None}]})
    assert (status, body["status"]) == (200, "ok")
    assert seen[0]["segments"][0].get("polarity") is None


def test_the_options_are_checked_before_the_segment_cap() -> None:
    """The shared validator's step-1 order is canonical, types before arity."""
    _governed()
    status, body, _, _ = _sql({**CALL, "segments": _segments(9), "segmentLogic": "xor"})
    _refused(status, body, "not_in_enum")


def test_an_unknown_namespace_is_404_before_the_options() -> None:
    _governed()
    event = {**_event({**CALL, "segmentLogic": 5}), "pathParameters": {"namespaceId": "N2"}}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        assert evaluate_metrics.handler(event, None)["statusCode"] == 404


def test_the_graph_route_gets_the_same_typed_refusals(tmp_path: Path) -> None:
    declare_member()
    body, runtime = _graph(tmp_path, {**SOCCER_MOMS_INTO_JAZZ, "segmentLogic": "or"})
    assert (body["code"], body["answerExecutions"], runtime.requests) == ("not_in_enum", 0, [])
    first, second = SOCCER_MOMS_INTO_JAZZ["segments"]
    body, runtime = _graph(tmp_path, {**SOCCER_MOMS_INTO_JAZZ, "segments": [first, {**second, "polarity": 2}]})
    assert (body["code"], body["answerExecutions"], runtime.requests) == ("invalid_type", 0, [])

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Below the binder, the compiler and the composer refuse an out-of-enum logic, never AND it.

Only the binder and ``resolve_call`` build these objects today, and both refuse first,
so these pins hold the rule at the layer that renders the group.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.call_binding import resolve_call
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import BoundSegment, ComposeOk, ComposeRefusal, MetricRead, Read, RefusalReason

from .test_call_binding_composition import _bound
from .test_composer import _call
from .test_metric_read_sql import CATALOG, JAZZ
from .test_tier1_composer_segment_logic import _JAZZ, _MOMS

pytestmark = pytest.mark.unit

_SEGMENTS = (BoundSegment("interested_in", {"topic": JAZZ}), BoundSegment("buyers"))
_OUT_OF_ENUM = {
    "lower_or": ("or", RefusalReason.NOT_IN_ENUM),
    "xor": ("XOR", RefusalReason.NOT_IN_ENUM),
    "trailing_space": ("AND ", RefusalReason.NOT_IN_ENUM),
    "empty": ("", RefusalReason.NOT_IN_ENUM),
    "number": (1, RefusalReason.INVALID_TYPE),
}


def _compiled(logic: object, metric: str = "sum_amount") -> CompiledRead | ComposeRefusal:
    return compile_read(MetricRead("customer", metric, _SEGMENTS, segment_logic=logic), CATALOG)  # type: ignore[arg-type]


@pytest.mark.parametrize("metric", ["sum_amount", "member_count"])
@pytest.mark.parametrize(("logic", "reason"), _OUT_OF_ENUM.values(), ids=_OUT_OF_ENUM.keys())
def test_compile_read_refuses_an_out_of_enum_logic(logic: object, reason: RefusalReason, metric: str) -> None:
    assert isinstance(_compiled("OR", metric), CompiledRead)
    refused = _compiled(logic, metric)
    assert isinstance(refused, ComposeRefusal) and refused.reason is reason, refused


@pytest.mark.parametrize(("logic", "reason"), _OUT_OF_ENUM.values(), ids=_OUT_OF_ENUM.keys())
def test_compose_refuses_an_out_of_enum_logic(logic: object, reason: RefusalReason) -> None:
    refused = compose(_call(_JAZZ, _MOMS, read=Read.COUNT, logic=logic))
    assert isinstance(refused, ComposeRefusal) and refused.reason is reason, refused


def test_a_null_logic_is_and_on_every_layer() -> None:
    and_read, null_read = _compiled("AND"), _compiled(None)
    assert isinstance(and_read, CompiledRead) and isinstance(null_read, CompiledRead), null_read
    assert null_read.sql == and_read.sql
    and_count = compose(_call(_JAZZ, _MOMS, read=Read.COUNT, logic="AND"))
    null_count = compose(_call(_JAZZ, _MOMS, read=Read.COUNT, logic=None))
    assert isinstance(null_count, ComposeOk) and isinstance(and_count, ComposeOk), null_count
    assert null_count.sql == and_count.sql
    call = resolve_call(Read.MEMBERS, [_bound()] * 2, logic=None)  # type: ignore[arg-type]
    assert not isinstance(call, ComposeRefusal) and call.logic == "AND", call


def test_and_and_or_still_compile_and_compose() -> None:
    for logic in ("AND", "OR"):
        assert isinstance(_compiled(logic), CompiledRead)
        assert isinstance(compose(_call(_JAZZ, _MOMS, read=Read.COUNT, logic=logic)), ComposeOk)

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exclusion as a per-condition flag (``polarity: "exclude"``), in an AND group with a positive condition.

An excluded segment compiles to ``NOT EXISTS`` on the entity key, AND-ed like the others, so it only
removes members and never adds rows. It is refused ``unsupported_composition`` inside an OR group
or when no condition is positive. A single flag (``COA_ALLOW_EXCLUSION``, default on, projected as
``MeasureCatalog.allow_exclusion``) turns it off, and ``polarity`` is then reserved as before
(``unsupported_feature``). This reverses the no-exclusion rule for this restricted form only.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_common import flags
from coa_serve.tier1.call_binding import bind_metric_request, resolve_call
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import (
    BoundSegment,
    ComposeOk,
    ComposeRefusal,
    MeasureCatalog,
    MetricRead,
    Polarity,
    Read,
    RefusalReason,
)

from .test_call_binding_composition import _bound as _members_bound
from .test_composer import _call
from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_JAZZ = {"segment": "interested_in", "params": {"topic": JAZZ}}
_BUYERS = {"segment": "buyers"}
_HEAD = (
    "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count\nFROM suite_d_fm.orders f\nWHERE "
)
_ORDERS = "EXISTS (SELECT 1 FROM suite_d_fm.orders s{i} WHERE s{i}.customer_id = f.customer_id)"
_INTERESTS = (
    "EXISTS (SELECT 1 FROM suite_d_fm.interests s{i} WHERE s{i}.customer_id = f.customer_id"
    " AND s{i}.topic = 'https://example.test/suite-d/id/topic/jazz' AND s{i}.score >= 0.5"
    " AND s{i}.evidence = 'observed')"
)


def _request(*segments: dict, **kw) -> dict:
    return {"entity": "customer", "segments": list(segments), "metrics": ["sum_amount"], **kw}


def _excluded(segment: dict) -> dict:
    return {**segment, "polarity": "exclude"}


def _bound(request: dict, catalog=CATALOG):
    return bind_metric_request(request, catalog)


async def _never(sql: str) -> list[dict[str, object]]:
    raise AssertionError(f"executed: {sql}")


# --- binding --------------------------------------------------------------------------------


def test_an_excluded_condition_binds_beside_a_positive_one() -> None:
    bound = _bound(_request(_BUYERS, _excluded(_JAZZ)))
    assert not isinstance(bound, ComposeRefusal), bound
    assert [s.exclude for s in bound.segments] == [False, True]


@pytest.mark.parametrize(
    "request_",
    [
        _request(_excluded(_JAZZ)),
        _request(_excluded(_JAZZ), _excluded(_BUYERS)),
        _request(_BUYERS, _excluded(_JAZZ), segmentLogic="OR"),
    ],
    ids=["only_excluded", "all_excluded", "inside_or"],
)
def test_exclusion_needs_an_and_group_with_a_positive_condition(request_: dict) -> None:
    bound = _bound(request_)
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.UNSUPPORTED_FEATURE, bound


@pytest.mark.parametrize("polarity", ["Exclude", "Include", "exclude ", "not", "", "EXCLUDE", "INCLUDE"])  # Smithy only
def test_an_unknown_polarity_is_not_in_enum(polarity: object) -> None:
    bound = _bound(_request(_BUYERS, {**_JAZZ, "polarity": polarity}))
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.NOT_IN_ENUM, bound


# coa_common.segment_options, the one reading: null is the default, a non-string is invalid_type.
@pytest.mark.parametrize("polarity", [True, 1, ["exclude"]])
def test_a_non_string_polarity_is_invalid_type(polarity: object) -> None:
    bound = _bound(_request(_BUYERS, {**_JAZZ, "polarity": polarity}))
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.INVALID_TYPE, bound


def test_a_null_polarity_includes() -> None:
    bound = _bound(_request(_BUYERS, {**_JAZZ, "polarity": None}))
    assert not isinstance(bound, ComposeRefusal) and bound == _bound(_request(_BUYERS, _JAZZ)), bound


def test_include_is_the_default_and_may_be_spelled_out() -> None:
    spelled = _bound(_request({**_BUYERS, "polarity": "include"}))
    assert not isinstance(spelled, ComposeRefusal) and spelled == _bound(_request(_BUYERS))


@pytest.mark.parametrize("polarity", [None, "include"])
def test_with_the_flag_off_an_include_or_null_polarity_is_served(polarity: object) -> None:
    off = dataclasses.replace(CATALOG, allow_exclusion=False)
    bound = _bound(_request({**_BUYERS, "polarity": polarity}, _JAZZ), off)
    assert not isinstance(bound, ComposeRefusal) and bound == _bound(_request(_BUYERS, _JAZZ), off), bound


def test_with_the_flag_off_an_unknown_polarity_is_still_not_in_enum() -> None:
    off = dataclasses.replace(CATALOG, allow_exclusion=False)
    bound = _bound(_request(_BUYERS, {**_JAZZ, "polarity": "EXCLUDE"}), off)
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.NOT_IN_ENUM, bound


def test_with_the_flag_off_polarity_stays_reserved() -> None:
    off = dataclasses.replace(CATALOG, allow_exclusion=False) if hasattr(CATALOG, "allow_exclusion") else CATALOG
    bound = _bound(_request(_BUYERS, _excluded(_JAZZ)), off)
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.UNSUPPORTED_FEATURE


@pytest.mark.asyncio
async def test_a_refused_exclusion_has_zero_executions() -> None:
    result = await evaluate_metrics(_request(_excluded(_JAZZ)), CATALOG, _never, guard=lambda _s: None)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.UNSUPPORTED_FEATURE
    assert result.answer_executions == 0


# --- compile and guard --------------------------------------------------------------------------


def _read(*segments: BoundSegment, metric: str = "sum_amount", **kw) -> MetricRead:
    return MetricRead("customer", metric, segments, **kw)


def _exclude(segment: BoundSegment) -> BoundSegment:
    return dataclasses.replace(segment, exclude=True)


_B = BoundSegment("buyers")
_J = BoundSegment("interested_in", {"topic": JAZZ, "threshold": 0.5, "evidence": "observed"})


def test_an_excluded_segment_is_an_anded_not_exists() -> None:
    compiled = compile_read(_read(_B, _exclude(_J)), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    assert compiled.sql == _HEAD + f"{_ORDERS.format(i=0)} AND NOT {_INTERESTS.format(i=1)}"
    assert measure_shape_error(compiled.sql, CATALOG) is None


def test_a_member_count_with_an_exclusion_counts_members_once() -> None:
    compiled = compile_read(_read(_B, _exclude(_J), metric="member_count"), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    assert compiled.sql.count("NOT EXISTS") == 1 and compiled.sql.startswith("SELECT COUNT(DISTINCT f.customer_id)")
    assert measure_shape_error(compiled.sql, CATALOG) is None


def test_trino_compiles_the_same_not_exists() -> None:
    compiled = compile_read(_read(_B, _exclude(_J)), _trino(CATALOG))
    assert isinstance(compiled, CompiledRead), compiled
    assert " AND NOT EXISTS (SELECT 1 FROM suite_d_fm.interests s1" in compiled.sql
    assert measure_shape_error(compiled.sql, _trino(CATALOG), dialect="TRINO") is None


@pytest.mark.parametrize(
    ("logic", "excluded"),
    [("OR", (False, True)), ("AND", (True,)), ("AND", (True, True))],
    ids=["inside_or", "only_excluded", "all_excluded"],
)
def test_the_compiler_refuses_what_the_binder_refuses(logic: str, excluded: tuple[bool, ...]) -> None:
    segments = [_exclude(s) if x else s for s, x in zip((_B, _J), excluded, strict=False)]
    refused = compile_read(_read(*segments, segment_logic=logic), CATALOG)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE


def _not_exists_sql() -> str:
    compiled = compile_read(_read(_B, _exclude(_J)), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled.sql


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.replace(f"{_ORDERS.format(i=0)} AND ", ""),  # no positive EXISTS left
        lambda s: s.replace(" AND NOT EXISTS", " OR NOT EXISTS").replace("WHERE ", "WHERE (") + ")",  # inside OR
        lambda s: s.replace("NOT EXISTS (SELECT 1", "NOT NOT EXISTS (SELECT 1"),  # double negation
    ],
    ids=["no_positive", "inside_or", "double_not"],
)
def test_the_guard_admits_not_exists_only_beside_a_positive_exists(mutate) -> None:
    sql = _not_exists_sql()
    assert measure_shape_error(sql, CATALOG) is None
    assert measure_shape_error(mutate(sql), CATALOG) is not None


def test_the_guard_refuses_not_exists_when_the_flag_is_off() -> None:
    sql = _not_exists_sql()
    assert measure_shape_error(sql, dataclasses.replace(CATALOG, allow_exclusion=False)) is not None


# --- the structured members/count call (resolve_call) follows the same rule --------------------


def _conditions(*excluded: bool):
    space, jazz = _members_bound()
    return [(space, dataclasses.replace(jazz, polarity=Polarity.EXCLUDE) if x else jazz) for x in excluded]


@pytest.mark.parametrize(
    ("logic", "excluded"),
    [("OR", (False, True)), ("AND", (True,)), ("AND", (True, True))],
    ids=["inside_or", "only_excluded", "all_excluded"],
)
def test_the_structured_call_refuses_exclusion_without_a_positive_and_group(
    logic: str, excluded: tuple[bool, ...]
) -> None:
    refused = resolve_call(Read.COUNT, _conditions(*excluded), logic=logic)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE, refused


def test_the_structured_call_excludes_beside_a_positive_condition() -> None:
    call = resolve_call(Read.COUNT, _conditions(False, True))
    assert not isinstance(call, ComposeRefusal), call
    composed = compose(call)
    assert isinstance(composed, ComposeOk) and composed.sql.count("NOT EXISTS") == 1, composed


def test_the_structured_call_refuses_exclusion_when_the_flag_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", "off")
    refused = resolve_call(Read.COUNT, _conditions(False, True))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE, refused


def test_the_composer_keeps_the_matchers_lone_negation_and_refuses_one_in_an_or_group() -> None:
    lone = compose(_call(_conditions(True)[0][1], read=Read.COUNT))
    assert isinstance(lone, ComposeOk) and "NOT EXISTS" in lone.sql, lone
    in_or = compose(_call(*[c for _, c in _conditions(False, True)], read=Read.COUNT, logic="OR"))
    assert isinstance(in_or, ComposeRefusal) and in_or.reason is RefusalReason.UNSUPPORTED_FEATURE


# --- aligned with the shared exclusion contract ---------------------------------


def test_the_smithy_spelling_excludes() -> None:
    bound = _bound(_request(_BUYERS, {**_JAZZ, "polarity": "exclude"}))
    assert not isinstance(bound, ComposeRefusal), bound
    assert [s.exclude for s in bound.segments] == [False, True]


@pytest.mark.parametrize(
    "request_",
    [
        _request(_excluded(_JAZZ)),
        _request(_excluded(_JAZZ), _excluded(_BUYERS)),
        _request(_BUYERS, _excluded(_JAZZ), segmentLogic="OR"),
    ],
    ids=["only_excluded", "all_excluded", "inside_or"],
)
def test_a_refused_exclusion_is_unsupported_feature_as_the_handler_refuses(request_: dict) -> None:
    bound = _bound(request_)
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.UNSUPPORTED_FEATURE, bound


@pytest.mark.parametrize("value", ["off", "false", "0"])
def test_the_single_flag_is_coa_allow_exclusion(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", value)
    assert MeasureCatalog(entities={}, datasets={}, relationships=(), segments={}, metrics={}).allow_exclusion is False
    refused = resolve_call(Read.COUNT, _conditions(False, True))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE


def test_tier1_reads_the_flag_through_the_one_shared_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flags, "ON", frozenset({"enabled"}))
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", "on")
    assert MeasureCatalog(entities={}, datasets={}, relationships=(), segments={}, metrics={}).allow_exclusion is False
    refused = resolve_call(Read.COUNT, _conditions(False, True))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE, refused

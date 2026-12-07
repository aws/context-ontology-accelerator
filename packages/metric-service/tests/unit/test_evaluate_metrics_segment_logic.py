# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""1-8 segment conditions in one flat AND/OR group, at the handler.

The segment count is capped by a configurable resource limit (``COA_MAX_SEGMENTS``, default 8); beyond it the
call is refused ``unsupported_composition`` (a profile limit, with ``profileVersion``) with 0 executions before
either seam, the code both seams and the reference rows use for too many segments. ``segmentLogic`` (``and`` | ``or``,
default ``and``) is handed to the seam as ``AND`` | ``OR``; absent or ``and`` is the seam's default and is
not sent. Filters stay AND-ed outside the group.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, _demo, declare_member
from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, ROUTE, _Executor, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
GRAPH_ITEM = {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}


def _event(call: dict[str, Any]) -> dict[str, Any]:
    return {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}


def _sql(call: dict[str, Any], env: dict[str, str] | None = None) -> tuple[int, dict[str, Any], _Executor, list[Any]]:
    executor, seen = _Executor([CELLS]), []
    real = evaluate_metrics.evaluate_metrics

    async def spy(request: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(request)
        return await real(request, *args, **kwargs)

    with (
        patch.dict("os.environ", env or {}, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
        patch.object(evaluate_metrics, "evaluate_metrics", spy),
    ):
        response = evaluate_metrics.handler(_event(call), None)
    return response["statusCode"], json.loads(response["body"]), executor, seen


class _Runtime:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def register_measures(self, *_: Any) -> None:
        return None

    def execute_measure(self, *_: Any, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(_[3] if len(_) > 3 else kwargs.get("request", {}))
        return {"status": "ok", "value": 2, "query": "SELECT 2"}


def _graph(tmp_path: Path, call: dict[str, Any], env: dict[str, str] | None = None) -> tuple[dict[str, Any], _Runtime]:
    runtime = _Runtime()
    environ = {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path)), "COA_LOCAL_DEMO": "1", **(env or {})}
    with (
        patch.dict("os.environ", environ, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"G1": GRAPH_ITEM})),
        patch("coa_metrics.api.graph_source._runtime", return_value=runtime),
    ):
        body: dict[str, Any] = json.loads(evaluate_metrics.handler(_event(call), None)["body"])
    return body, runtime


def _segments(n: int) -> list[dict[str, Any]]:
    return [{"segment": "real"} for _ in range(n)]


def test_more_segments_than_the_limit_is_a_profile_limit_with_no_execution() -> None:
    _governed()
    status, body, executor, seen = _sql({**CALL, "segments": _segments(9)})
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (
        200,
        "refused",
        "unsupported_composition",
        0,
    )
    assert body["profileVersion"] == "0.1.0"
    assert executor.calls == [] and seen == []


def test_the_limit_is_configurable() -> None:
    _governed()
    _, body, _, seen = _sql({**CALL, "segments": _segments(4)}, {"COA_MAX_SEGMENTS": "3"})
    assert (body["code"], seen) == ("unsupported_composition", [])
    _, body, _, seen = _sql({**CALL, "segments": _segments(3)}, {"COA_MAX_SEGMENTS": "3"})
    assert len(seen) == 1  # the cap of 3 is not the refusal; the seam was reached


@pytest.mark.parametrize(("logic", "seam"), [(None, None), ("AND", None), ("OR", "OR")])
def test_segment_logic_reaches_the_sql_seam(logic: str | None, seam: str | None) -> None:
    _governed()
    call = {**CALL, "segments": _segments(2)} | ({"segmentLogic": logic} if logic else {})
    status, _, _, seen = _sql(call)
    assert status == 200 and len(seen) == 1
    assert seen[0].get("segmentLogic") == seam


def test_an_unknown_segment_logic_is_not_in_enum() -> None:
    """A typed refusal (was a schema-check 400); the full matrix is in test_evaluate_metrics_segment_options."""
    _governed()
    status, body, executor, seen = _sql({**CALL, "segmentLogic": "xor"})
    assert (status, body["code"], body["answerExecutions"], executor.calls, seen) == (200, "not_in_enum", 0, [], [])


def test_the_graph_route_gets_the_same_logic_and_limit(tmp_path: Path) -> None:
    declare_member()
    body, runtime = _graph(tmp_path, {**SOCCER_MOMS_INTO_JAZZ, "segmentLogic": "OR"})
    assert body["status"] == "ok" and runtime.requests[0].get("segmentLogic") == "OR"
    body, runtime = _graph(tmp_path, {**SOCCER_MOMS_INTO_JAZZ, "segments": _segments(9)})
    assert (body["code"], body["answerExecutions"], runtime.requests) == ("unsupported_composition", 0, [])


@pytest.mark.parametrize(
    "extra", [{"segments": _segments(9)}, {"segments": [{"segment": "real", "polarity": "exclude"}]}]
)
def test_an_unknown_namespace_is_404_before_the_cap_or_the_exclusion_check(extra: dict[str, Any]) -> None:
    """m-6: the namespace is resolved first, as for every other refusal."""
    _governed()
    event = {**_event({**CALL, **extra}), "pathParameters": {"namespaceId": "N2"}}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 404


class _MembersRuntime(_Runtime):
    def execute_measure(self, *_: Any, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(_[3])
        return {"status": "ok", "members": ["https://example.test/m/1", "https://example.test/m/2"], "query": "SELECT"}


def test_a_members_read_is_declared_and_its_members_reach_the_wire(tmp_path: Path) -> None:
    """The affinity demo's members reads (read: members, maxMembers) through the API."""
    declare_member()
    runtime = _MembersRuntime()
    environ = {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path)), "COA_LOCAL_DEMO": "1"}
    call = {"entity": "member", "segments": SOCCER_MOMS_INTO_JAZZ["segments"], "read": "members", "maxMembers": 40}
    with (
        patch.dict("os.environ", environ, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"G1": GRAPH_ITEM})),
        patch("coa_metrics.api.graph_source._runtime", return_value=runtime),
    ):
        response = evaluate_metrics.handler(_event(call), None)
    body = json.loads(response["body"])
    assert response["statusCode"] == 200 and body["members"] == ["https://example.test/m/1", "https://example.test/m/2"]
    parsed = EvaluateMetricsResponseContent.model_validate(body).model_dump(by_alias=True, exclude_none=True)
    assert parsed["members"] == body["members"]
    assert runtime.requests[0]["read"] == "members" and runtime.requests[0]["maxMembers"] == 40


def _segments_on_two_member_spaces() -> None:
    """The examples' member space plus a second graph entity, each with one governed segment."""
    declare_member()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    person = "https://example.test/schema/Person"
    catalog.create_dataset(
        "N1",
        {
            "name": "people",
            "source": {"dataSourceId": "G1", "graphClass": person},
            "primaryKey": ["person"],
            "fields": [{"name": "person", "datatype": "iri"}],
        },
    )
    entities = {e.name: e.entity_id for e in catalog.entities("N1")}
    other = catalog.create_entity(
        "N1", {"name": "person", "identity": {"kind": "RDF_IRI", "class": person, "memberVariable": "person"}}
    )
    for name, entity_id in (("on_member", entities["member"]), ("on_person", other.entity_id)):
        catalog.create_segment(
            "N1",
            {"name": name, "scope": {"entityId": entity_id}, "body": {"sparql": "?member <https://example.test/p> ?o"}},
        )


@pytest.mark.parametrize("logic", ["OR", "AND"])
@pytest.mark.parametrize(
    "read", [{"read": "count"}, {"read": "members", "maxMembers": 50}, {"metrics": ["member_count"]}]
)
def test_segments_of_another_member_space_are_incompatible_member_on_the_graph_route(
    tmp_path: Path, logic: str, read: dict[str, Any]
) -> None:
    """Until the graph route handles it, the API refuses a mixed-identity group itself."""
    _segments_on_two_member_spaces()
    call = {"entity": "member", "segments": [{"segment": "on_member"}, {"segment": "on_person"}], "segmentLogic": logic}
    body, runtime = _graph(tmp_path, call | read)
    assert (body["status"], body["code"], body["answerExecutions"], runtime.requests) == (
        "refused",
        "incompatible_member",
        0,
        [],
    )
    body, runtime = _graph(tmp_path, {**call, "segments": [{"segment": "on_member"}]} | read)
    assert body["status"] == "ok" and len(runtime.requests) == 1


@pytest.mark.parametrize(
    ("segments", "logic"),
    [
        (["not_in_the_store"], "AND"),
        (["on_member", "not_in_the_store"], "AND"),
        (["on_member", "not_in_the_store"], "OR"),
        (["on_member", "on_member", "not_in_the_store"], "AND"),
    ],
    ids=["one", "two-and", "or", "three-and"],
)
def test_a_segment_the_store_does_not_hold_is_refused_in_every_shape(
    tmp_path: Path, segments: list[str], logic: str
) -> None:
    """The graph route refuses any reference the store does not resolve uniquely."""
    _segments_on_two_member_spaces()
    call = {"entity": "member", "segments": [{"segment": s} for s in segments], "segmentLogic": logic, "read": "count"}
    body, runtime = _graph(tmp_path, call)
    assert (body["status"], body["code"], body["answerExecutions"], runtime.requests) == (
        "refused",
        "unknown_metric",
        0,
        [],
    )


def test_a_pin_on_a_segment_the_store_does_not_hold_is_not_served(tmp_path: Path) -> None:
    """A pinned revision on an unresolved segment does not slip past the check."""
    _segments_on_two_member_spaces()
    call = {"entity": "member", "segments": [{"segment": "not_in_the_store", "expectedRevision": 99}], "read": "count"}
    body, runtime = _graph(tmp_path, call)
    assert (body["code"], body["answerExecutions"], runtime.requests) == ("unknown_metric", 0, [])


def test_a_raised_segment_limit_reaches_tier1(monkeypatch: pytest.MonkeyPatch) -> None:
    """m-5: COA_MAX_SEGMENTS above 8 raises the compiler's ceiling too (measure_catalog)."""
    _governed()
    seen: list[int] = []
    real = evaluate_metrics.measure_catalog

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("max_segments", -1))
        return real(*args, **kwargs)

    monkeypatch.setattr(evaluate_metrics, "measure_catalog", spy)
    status, body, executor, _ = _sql({**CALL, "segments": _segments(10)}, {"COA_MAX_SEGMENTS": "12"})
    assert seen == [12]
    assert body.get("code") != "unsupported_composition" and (status, len(executor.calls)) == (200, 1), body


def test_the_sql_seam_gets_the_remaining_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tier1 bounds its one execution by what is left of the request's deadline."""
    _governed()
    seen: list[Any] = []
    real = evaluate_metrics.evaluate_metrics

    async def spy(request: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("deadline_s"))
        return await real(request, *args, **kwargs)

    monkeypatch.setattr(evaluate_metrics, "evaluate_metrics", spy)
    _sql({**CALL, "timeoutMs": 5000})
    assert len(seen) == 1 and seen[0] is not None and 3.5 < seen[0] <= 5.0, seen


def test_an_or_group_is_served_on_the_sql_route() -> None:
    """After the sql-agg merge (a7f6461), the SQL seam serves segmentLogic OR: one statement, an OR group."""
    _governed()
    status, body, executor, _ = _sql({**CALL, "segments": _segments(2), "segmentLogic": "OR"})
    assert (status, body["status"], len(executor.calls)) == (200, "ok", 1), body
    assert " OR " in executor.calls[0][0].upper()

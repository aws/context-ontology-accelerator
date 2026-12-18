# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The simple form of an engine read: the segments inline, the class last, answer cells only, no Neptune hint.

Counts, MIN, MAX, SUM, AVG of a member's own value and members reads over AND-ed, included segments are sent as the
shapes Neptune's default engine answers in seconds (measured on a large cluster). The answers equal the EXISTS form's
(a member reached twice counts once, an untyped member is no member); the one gap is the IRI check on members, which
this form does not make (a blank-node member is counted, a returned one is refused). Every other read keeps its text.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from measure_support import (
    CREDIT,
    CUSTOMER,
    ID,
    MEASURES,
    OPERA,
    POLICY,
    RDF_TYPE,
    SCHEMA,
    XSD,
    interest,
    write_fixture,
)

from coa_metric_graph.measure_compiler import FLAT_SETTING, SIMPLE_SETTING, simple_reads_enabled
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_members import compile_members, guard_filtered_members
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneExecutor
from coa_metric_graph.remote_engine import GuardedQuery

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]

GRAPH = "https://example.test/fm/graph"
TYPE = f"?member <{RDF_TYPE}> <{CUSTOMER}> ."
VALUE = f"?member <{CREDIT}> ?v ."
JAZZ_FAN = {"segment": "interested_in", "params": {"topic": ID + "jazz", "threshold": 0.5}}
BUYERS = {"segment": "buyers"}
EVERYONE = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "everyone",
    "body": f"?member <{RDF_TYPE}> <{CUSTOMER}> .",
    "parameters": {},
}
# Z is not of the class but matches the jazz segment and has a credit; C1 matches it through two affinities.
UNTYPED = f'<{ID}Z> <{SCHEMA}affinity> <{ID}i9> ; <{SCHEMA}credit> "7000.00"^^<{XSD}decimal> . '
UNTYPED += f'<{ID}i9> <{SCHEMA}target> <{ID}jazz> ; <{SCHEMA}score> "0.95"^^<{XSD}decimal> .'


def files(tmp_path: Path, variant: str = "CREDIT", extra: str = UNTYPED) -> tuple[Path, Path, Path]:
    catalog = copy.deepcopy(MEASURES)
    measures = catalog["measures"]
    assert isinstance(measures, dict)
    for name, aggregate in (("sum", "SUM"), ("avg", "AVG"), ("min", "MIN"), ("max", "MAX")):
        measures[f"{name}_credit"] = {"aggregate": aggregate, "value": CREDIT, "valueScale": 2}
    policy = {**POLICY, CREDIT: {"functional": True, "datatypes": [XSD + "decimal"]}}
    found = write_fixture(tmp_path, variant, policy=policy, measures=catalog, extra_segments=(EVERYONE,))
    if extra:
        trig = next(path for path in tmp_path.iterdir() if path.suffix == ".trig")
        text = trig.read_text()
        trig.write_text(text[: text.rindex("}")] + extra + "\n}\n")
    return found


def count_read(*segments: dict[str, object], **more: object) -> dict[str, object]:
    return {"segments": list(segments), "metrics": ["member_count"], **more}


def measure_read(metric: str, *segments: dict[str, object]) -> dict[str, object]:
    return {"segments": list(segments), "metrics": [metric]}


def members_read(*segments: dict[str, object], limit: int = 10) -> dict[str, object]:
    return {"segments": list(segments), "read": "members", "maxMembers": limit}


def compiled(paths: tuple[Path, Path, Path], read: dict[str, object]) -> MeasureCompiled:
    item = compile_measure(*paths, read, anchor=True)
    assert isinstance(item, MeasureCompiled)
    return item


def members_compiled(paths: tuple[Path, Path, Path], read: dict[str, object]) -> MeasureCompiled:
    item, _ = compile_members(*paths[:2], read, paths[2], anchor=True)
    assert isinstance(item, MeasureCompiled)
    return item


def without_value(result: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in result.items() if key != "query"}


BAD_CELL = '(SUM(IF(DATATYPE(?v) IN (<http://www.w3.org/2001/XMLSchema#decimal>) && REGEX(STR(?v), "'
OLD_ONLY = ("?invalid", "EXISTS", "ORDER BY", "GROUP BY", "useDFE", "joinOrder")

# ---- the emitted text ----


def test_a_one_segment_count_is_the_inline_pattern_with_the_class_last(tmp_path: Path) -> None:
    item = compiled(files(tmp_path), count_read(JAZZ_FAN))
    assert item.spec.simple and not item.spec.flat and not item.spec.anchor
    head = (
        f"SELECT (COUNT(DISTINCT ?member) AS ?count) WHERE {{ GRAPH <{GRAPH}> {{ ?c0_v0 <{SCHEMA}target> <{ID}jazz> . "
    )
    assert item.query.startswith(head) and item.query.endswith(f" {TYPE} }} }} LIMIT 1")
    assert f"?member <{SCHEMA}affinity> ?c0_v0 ." in item.query and "?c0_v2 >= " in item.query
    assert not any(part in item.query for part in OLD_ONLY) and "SELECT DISTINCT" not in item.query


def test_a_two_segment_count_leads_with_the_segment_that_has_a_constant(tmp_path: Path) -> None:
    paths = files(tmp_path)
    texts = {compiled(paths, count_read(*order)).query for order in ((BUYERS, JAZZ_FAN), (JAZZ_FAN, BUYERS))}
    assert len(texts) == 1
    (query,) = texts
    assert query.index(f"<{ID}jazz>") < query.index(f"?member <{SCHEMA}placed>") < query.index(TYPE)


def test_a_universe_count_is_a_plain_count_of_the_class(tmp_path: Path) -> None:
    item = compiled(files(tmp_path), count_read({"segment": "everyone"}))
    assert item.query == f"SELECT (COUNT(?member) AS ?count) WHERE {{ GRAPH <{GRAPH}> {{ {TYPE} }} }} LIMIT 1"


@pytest.mark.parametrize("aggregate", ["min", "max"])
def test_min_and_max_are_the_bare_aggregate_over_the_pattern(tmp_path: Path, aggregate: str) -> None:
    item = compiled(files(tmp_path), measure_read(f"{aggregate}_credit", JAZZ_FAN))
    name = aggregate.upper()
    assert item.query.startswith(f"SELECT ({name}(?v) AS ?{aggregate}) (SUM(IF(")
    assert f", 0, 1)) AS ?bad) WHERE {{ GRAPH <{GRAPH}> {{ ?c0_v0 " in item.query
    assert item.query.endswith(f" {TYPE} {VALUE} }} }} LIMIT 1")
    assert BAD_CELL in item.query and "?members" not in item.query  # no fan-out cell: the rows are not de-duplicated
    assert not any(part in item.query for part in (*OLD_ONLY, "SELECT DISTINCT", "?rows", "?facts", "?nonNumeric"))


@pytest.mark.parametrize("metric", ["sum_credit", "avg_credit"])
def test_sum_and_avg_add_each_member_once_through_a_distinct_subquery(tmp_path: Path, metric: str) -> None:
    item = compiled(files(tmp_path), measure_read(metric, JAZZ_FAN))
    head = "SELECT (SUM(IF(DATATYPE(?v) IN (<http://www.w3.org/2001/XMLSchema#decimal>) && REGEX(STR(?v), "
    assert (
        item.query.startswith(head)
        and ", ?v, 0)) AS ?sum) (COUNT(?v) AS ?n) (COUNT(DISTINCT ?member) AS ?members)" in item.query
    )
    assert BAD_CELL in item.query and ", 0, 1)) AS ?bad)" in item.query
    assert f" WHERE {{ {{ SELECT DISTINCT ?member ?v WHERE {{ GRAPH <{GRAPH}> {{ " in item.query
    assert item.query.endswith(f" {TYPE} {VALUE} }} }} }} }} LIMIT 1")
    assert not any(part in item.query for part in OLD_ONLY)


def test_a_bare_sum_needs_no_subquery(tmp_path: Path) -> None:
    item = compiled(files(tmp_path), measure_read("sum_credit", {"segment": "everyone"}))
    assert f" AS ?bad) WHERE {{ GRAPH <{GRAPH}> {{ {TYPE} {VALUE} }} }} LIMIT 1" in item.query
    assert "SELECT DISTINCT" not in item.query


def test_a_members_read_is_distinct_members_with_no_ordering(tmp_path: Path) -> None:
    item = members_compiled(files(tmp_path), members_read(BUYERS, JAZZ_FAN))
    assert item.spec.simple
    assert item.query.startswith(f"SELECT DISTINCT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?c0_v0 <{SCHEMA}target> ")
    assert item.query.endswith(f" {TYPE} }} }} LIMIT 11")
    assert not any(part in item.query for part in OLD_ONLY)
    other = members_compiled(files(tmp_path), members_read(JAZZ_FAN, BUYERS))
    assert other.query == item.query


@pytest.mark.parametrize("value", ["false", "0", "no"])
def test_the_setting_off_restores_the_older_texts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    paths = files(tmp_path)
    monkeypatch.setenv(SIMPLE_SETTING, value)
    assert not simple_reads_enabled()
    count = compiled(paths, count_read(JAZZ_FAN))
    assert not count.spec.simple and count.spec.flat and "?invalid" in count.query  # the flat DFE form
    monkeypatch.setenv(FLAT_SETTING, "false")
    count = compiled(paths, count_read(JAZZ_FAN))
    assert not count.spec.simple and count.spec.anchor == (0,) and "?invalid" in count.query  # the anchored form
    total = compiled(paths, measure_read("sum_credit", JAZZ_FAN))
    assert not total.spec.simple and total.spec.anchor == (0,) and "?nonNumeric" in total.query
    members = members_compiled(paths, members_read(JAZZ_FAN))
    assert not members.spec.simple and "GROUP BY ?member" in members.query


def test_the_simple_form_wins_over_the_flat_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAT_SETTING, "true")
    item = compiled(files(tmp_path), count_read(JAZZ_FAN))
    assert item.spec.simple and not item.spec.flat


def test_a_local_read_keeps_the_exists_form(tmp_path: Path) -> None:
    item = compile_measure(*files(tmp_path), count_read(JAZZ_FAN))
    assert isinstance(item, MeasureCompiled) and not item.spec.simple and "FILTER EXISTS" in item.query


UNCHANGED = {
    "or": count_read(JAZZ_FAN, BUYERS, segmentLogic="OR"),
    "exclude": count_read(BUYERS, {**JAZZ_FAN, "polarity": "exclude"}),
    "group-by": {**count_read(JAZZ_FAN), "groupBy": [{"field": "region"}]},
    "fact-sum": measure_read("sum_amount", JAZZ_FAN),
    "order-count": measure_read("order_count", JAZZ_FAN),
    "key-count": measure_read("product_count", JAZZ_FAN),
    "sum-grouped": {**measure_read("sum_credit", JAZZ_FAN), "groupBy": [{"field": "region"}]},
    "sum-or": measure_read("sum_credit", JAZZ_FAN, BUYERS) | {"segmentLogic": "OR"},
}


@pytest.mark.parametrize("name", UNCHANGED)
def test_every_other_read_keeps_its_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    paths = files(tmp_path)
    on = compile_measure(*paths, UNCHANGED[name], anchor=True)
    monkeypatch.setenv(SIMPLE_SETTING, "false")
    off = compile_measure(*paths, UNCHANGED[name], anchor=True)
    assert on.query == off.query and not on.spec.simple  # type: ignore[union-attr]


# ---- the guard admits the simple text only for the spec it belongs to ----

TAMPERED = {
    "constant": lambda query: query.replace(f"<{ID}jazz>", f"<{ID}opera>"),
    "no-class": lambda query: query.replace(TYPE, ""),
    "extra-triple": lambda query: query.replace(TYPE, f"?member <{SCHEMA}placed> ?extra . {TYPE}"),
    "no-distinct": lambda query: query.replace("COUNT(DISTINCT ?member)", "COUNT(?member)"),
    "other-limit": lambda query: query.replace("LIMIT 1", "LIMIT 2"),
    "other-cell": lambda query: query.replace("AS ?count", "AS ?other"),
    "exists": lambda query: query.replace(TYPE, f"{TYPE} FILTER EXISTS {{ ?member <{SCHEMA}placed> ?o }}"),
}


@pytest.mark.parametrize("name", TAMPERED)
def test_the_guard_refuses_a_simple_count_that_differs_from_its_spec(tmp_path: Path, name: str) -> None:
    item = compiled(files(tmp_path), count_read(JAZZ_FAN))
    guard_measure_query(item.query, item.spec, item.source)
    changed = TAMPERED[name](item.query)
    assert changed != item.query
    with pytest.raises(AdmissionError):
        guard_measure_query(changed, item.spec, item.source)


def test_the_guard_refuses_a_sum_without_its_distinct_subquery(tmp_path: Path) -> None:
    item = compiled(files(tmp_path), measure_read("sum_credit", JAZZ_FAN))
    guard_measure_query(item.query, item.spec, item.source)
    plain = item.query.replace("{ SELECT DISTINCT ?member ?v WHERE ", "{ SELECT ?member ?v WHERE ")
    with pytest.raises(AdmissionError) as error:
        guard_measure_query(plain, item.spec, item.source)
    assert error.value.payload.code == "final_query_shape"


def test_the_guard_refuses_a_simple_text_for_a_spec_that_is_not_simple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = files(tmp_path)
    simple = compiled(paths, count_read(JAZZ_FAN))
    monkeypatch.setenv(SIMPLE_SETTING, "false")
    monkeypatch.setenv(FLAT_SETTING, "false")
    exists = compiled(paths, count_read(JAZZ_FAN))
    with pytest.raises(AdmissionError) as error:
        guard_measure_query(simple.query, exists.spec, simple.source)
    assert error.value.payload.code == "final_query_shape"


@pytest.mark.parametrize(
    "update",
    [
        {"excluded": (1,)},
        {"segment_logic": "OR", "segment_group": 2},
        {"segment_groups": (("AND", (0, 1)),)},
        {"dimension": object()},
        {"flat": True},
        {"anchor_text": "x"},
    ],
)
def test_the_guard_refuses_a_simple_spec_the_compiler_may_not_simplify(
    tmp_path: Path, update: dict[str, object]
) -> None:
    item = compiled(files(tmp_path), count_read(JAZZ_FAN, BUYERS))
    spec = item.spec.model_copy(update=update)
    with pytest.raises(AdmissionError) as error:
        guard_measure_query(item.query, spec, item.source)
    assert error.value.payload.code == "final_query_shape"


@pytest.mark.parametrize(
    "edit",
    [
        lambda query: query + " ORDER BY ?member",
        lambda query: query.replace("LIMIT 11", "LIMIT 12"),
        lambda query: query.replace("SELECT DISTINCT", "SELECT"),
        lambda query: query.replace(TYPE, ""),
        lambda query: query.replace(f"<{ID}jazz>", f"<{ID}opera>"),
    ],
)
def test_the_members_guard_refuses_a_text_that_differs_from_its_spec(tmp_path: Path, edit: object) -> None:
    item = members_compiled(files(tmp_path), members_read(JAZZ_FAN))
    guard_filtered_members(item.query, item.spec, item.source, limit=11)
    changed = edit(item.query)  # type: ignore[operator]
    assert changed != item.query
    with pytest.raises(AdmissionError):
        guard_filtered_members(changed, item.spec, item.source, limit=11)


# ---- Neptune gets the text and its timeout, no other hint ----


class Recorder:
    """An engine that records the guarded query and answers a fixed results document."""

    row_cap = 10

    def __init__(self, columns: list[str], rows: list[dict[str, dict[str, str]]]) -> None:
        self.sent: list[GuardedQuery] = []
        self.body = json.dumps({"head": {"vars": columns}, "results": {"bindings": rows}}).encode()

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        self.sent.append(query)
        return self.body


def integer(value: int) -> dict[str, str]:
    return {"type": "literal", "datatype": XSD + "integer", "value": str(value)}


def decimal(value: str) -> dict[str, str]:
    return {"type": "literal", "datatype": XSD + "decimal", "value": value}


def test_the_simple_read_is_sent_with_the_timeout_hint_only(tmp_path: Path) -> None:
    engine = Recorder(["count"], [{"count": integer(2)}])
    answer = execute_measure(*files(tmp_path), count_read(JAZZ_FAN), engine=engine)  # type: ignore[arg-type]
    (sent,) = engine.sent
    assert answer["value"] == 2 and (sent.dfe, sent.anchored) == (False, False)
    posted: list[bytes] = []

    def http(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        posted.append(body)
        return HttpResponse(200, engine.body)

    NeptuneExecutor(
        endpoint="https://db.example:8182", region="us-east-1", http=http, signer=lambda u, b, h: dict(h)
    ).select(sent, 12)
    (text,) = parse_qs(posted[0].decode("ascii"))["query"]
    # Neptune's own timeout sits a margin below the 12 s client deadline, so the engine gives up first
    assert text.count("QueryHints#") == 2 and "queryTimeout> 11000" in text
    assert "useDFE" not in text and "joinOrder" not in text


# ---- decoding the cells ----


def run(tmp_path: Path, read: dict[str, object], columns: list[str], rows: list[dict[str, dict[str, str]]]) -> dict:
    return execute_measure(*files(tmp_path), read, engine=Recorder(columns, rows))  # type: ignore[arg-type,return-value]


def test_a_count_reads_its_cell(tmp_path: Path) -> None:
    assert run(tmp_path, count_read(JAZZ_FAN), ["count"], [{"count": integer(123490820)}])["value"] == 123490820
    assert run(tmp_path, count_read(JAZZ_FAN), ["count"], [])["value"] == 0


def zero() -> dict[str, str]:
    return integer(0)


@pytest.mark.parametrize("name", ["min", "max"])
def test_min_and_max_read_their_cell_at_the_declared_scale(tmp_path: Path, name: str) -> None:
    read, columns = measure_read(f"{name}_credit", JAZZ_FAN), [name, "bad"]
    assert run(tmp_path, read, columns, [{name: decimal("48"), "bad": zero()}])["value"] == "48.00"
    assert run(tmp_path, read, columns, [{"bad": zero()}])["value"] is None  # nothing qualifies: the cell is unbound
    assert run(tmp_path, read, columns, [{}])["value"] is None
    assert run(tmp_path, read, columns, [])["value"] is None


def test_a_sum_reads_the_sum_and_the_value_count(tmp_path: Path) -> None:
    read, columns = measure_read("sum_credit", JAZZ_FAN), ["sum", "n", "members", "bad"]
    one = {"sum": decimal("92780"), "n": integer(2), "members": integer(2), "bad": zero()}
    assert run(tmp_path, read, columns, [one])["value"] == "92780.00"
    none = {"sum": decimal("0"), "n": zero(), "members": zero(), "bad": zero()}
    assert run(tmp_path, read, columns, [none])["value"] is None


def test_an_average_decodes_from_the_sum_and_the_value_count(tmp_path: Path) -> None:
    read, columns = measure_read("avg_credit", JAZZ_FAN), ["sum", "n", "members", "bad"]
    some = {"sum": decimal("1500"), "n": integer(3), "members": integer(3), "bad": zero()}
    answer = run(tmp_path, read, columns, [some])
    assert answer["value"] == {"avg": "500.00000000", "sum": "1500.00", "count": 3}
    none = {"sum": decimal("0"), "n": zero(), "members": zero(), "bad": zero()}
    assert run(tmp_path, read, columns, [none])["value"] == {"avg": None, "sum": None, "count": 0}


@pytest.mark.parametrize("metric", ["sum_credit", "avg_credit"])
def test_a_member_with_two_values_is_a_fan_out(tmp_path: Path, metric: str) -> None:
    row = {"sum": decimal("1730"), "n": integer(5), "members": integer(4), "bad": zero()}
    result = run(tmp_path, measure_read(metric, JAZZ_FAN), ["sum", "n", "members", "bad"], [row])
    assert (result["status"], result["code"]) == ("refused", "fan_out_detected")


@pytest.mark.parametrize("metric", ["sum_credit", "avg_credit", "min_credit", "max_credit"])
def test_values_outside_the_declared_type_refuse_before_the_value_is_used(tmp_path: Path, metric: str) -> None:
    columns = ["sum", "n", "members", "bad"] if metric[:3] in {"sum", "avg"} else [metric[:3], "bad"]
    row = {name: integer(1) for name in columns}
    result = run(tmp_path, measure_read(metric, JAZZ_FAN), columns, [row])
    assert (result["status"], result["code"]) == ("refused", "invalid_measure_value")


@pytest.mark.parametrize(
    ("read", "columns"),
    [
        (count_read(JAZZ_FAN), ["count", "invalid"]),
        (measure_read("max_credit", JAZZ_FAN), ["max", "rows"]),
        (measure_read("max_credit", JAZZ_FAN), ["max"]),
        (measure_read("sum_credit", JAZZ_FAN), ["sum", "n"]),
    ],
)
def test_a_result_with_other_columns_is_malformed(tmp_path: Path, read: dict[str, object], columns: list[str]) -> None:
    result = run(tmp_path, read, columns, [{name: integer(1) for name in columns}])
    assert (result["status"], result["code"]) == ("malformed", "malformed_result")


def test_a_members_read_reads_its_member_cells(tmp_path: Path) -> None:
    rows = [{"member": {"type": "uri", "value": f"{ID}C2"}}, {"member": {"type": "uri", "value": f"{ID}C1"}}]
    answer = run(tmp_path, members_read(JAZZ_FAN, limit=5), ["member"], rows)
    assert [item["value"] for item in answer["members"]] == [f"{ID}C1", f"{ID}C2"] and "partial" not in answer
    more = run(tmp_path, members_read(JAZZ_FAN, limit=1), ["member"], rows)
    assert (more["status"], more["code"]) == ("refused", "row_limit") and "members" not in more  # a row past the bound
    stale = run(tmp_path, members_read(JAZZ_FAN), ["member", "invalid"], rows)
    assert stale["code"] == "malformed_result"


# ---- the same answers as the EXISTS form on the local engine ----

READS = {
    "count": count_read(JAZZ_FAN),
    "count-two": count_read(JAZZ_FAN, BUYERS),
    "universe": count_read({"segment": "everyone"}),
    "empty": count_read(JAZZ_FAN, {"segment": "interested_in", "params": {"topic": OPERA}}),
    "sum": measure_read("sum_credit", JAZZ_FAN),
    "sum-universe": measure_read("sum_credit", {"segment": "everyone"}),
    "avg": measure_read("avg_credit", JAZZ_FAN),
    "min": measure_read("min_credit", JAZZ_FAN),
    "max": measure_read("max_credit", JAZZ_FAN),
    "members": members_read(JAZZ_FAN),
    "members-two": members_read(JAZZ_FAN, BUYERS),
}


@pytest.mark.parametrize("name", READS)
def test_the_simple_and_exists_forms_answer_the_same(tmp_path: Path, name: str) -> None:
    """C1 matches the jazz segment through two affinities; Z, untyped, matches it too and is no member."""
    paths = files(tmp_path)
    simple = execute_measure(*paths, READS[name], anchor=True)
    exists = execute_measure(*paths, READS[name])
    assert simple["status"] == "ok", simple
    assert "EXISTS" not in str(simple["query"]) and "EXISTS" in str(exists["query"])
    assert without_value(simple) == without_value(exists)
    assert f"{ID}Z" not in str(simple)


def test_a_member_reached_twice_is_counted_and_summed_once(tmp_path: Path) -> None:
    paths = files(tmp_path)
    assert execute_measure(*paths, READS["count"], anchor=True)["value"] == 2  # C1 (twice) and C2
    assert execute_measure(*paths, READS["sum"], anchor=True)["value"] == "1500.00"  # 1000 + 500, not 2500 or 8500
    avg = execute_measure(*paths, READS["avg"], anchor=True)["value"]
    assert avg == {"avg": "750.00000000", "sum": "1500.00", "count": 2}
    assert execute_measure(*paths, READS["min"], anchor=True)["value"] == "500.00"
    assert execute_measure(*paths, READS["max"], anchor=True)["value"] == "1000.00"
    members = execute_measure(*paths, READS["members"], anchor=True)["members"]
    assert [item["value"] for item in members] == [f"{ID}C1", f"{ID}C2"]  # type: ignore[index]


def test_an_untyped_member_is_never_counted(tmp_path: Path) -> None:
    paths = files(tmp_path)
    assert execute_measure(*paths, count_read(JAZZ_FAN), anchor=True)["value"] == 2
    assert execute_measure(*paths, measure_read("max_credit", JAZZ_FAN), anchor=True)["value"] == "1000.00"  # not 7000


def test_a_blank_node_member_is_not_refused_in_a_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The known gap: the identity check is not made. The older shapes refuse; the simple ones count it."""
    paths = files(tmp_path, "BNODE_MEMBER", extra="")
    read = count_read(interest())
    simple = execute_measure(*paths, read, anchor=True)
    assert (simple["status"], simple["value"]) == ("ok", 3)  # C1, C2 and the blank node
    monkeypatch.setenv(SIMPLE_SETTING, "false")
    monkeypatch.setenv(FLAT_SETTING, "false")
    older = execute_measure(*paths, read, anchor=True)
    assert (older["status"], older["code"]) == ("refused", "invalid_member")


def test_a_blank_node_member_a_members_read_returns_is_refused(tmp_path: Path) -> None:
    paths = files(tmp_path, "BNODE_MEMBER", extra="")
    result = execute_measure(*paths, members_read(interest()), anchor=True)
    assert (result["status"], result["code"]) == ("refused", "invalid_member")


def test_the_members_read_refuses_a_member_set_past_its_bound_row_limit(tmp_path: Path) -> None:
    result = execute_measure(*files(tmp_path), members_read(JAZZ_FAN, limit=1), anchor=True)
    assert (result["status"], result["code"]) == ("refused", "row_limit") and "members" not in result


# ---- value checks and fan-out on the local engine (no extra scan, no subquery) ----


def credit(member: str, value: str) -> str:
    return f"<{ID}{member}> <{CREDIT}> {value} . "


DOUBLE = f'"1e3"^^<{XSD}double>'
INTEGER = f'"5"^^<{XSD}integer>'
ABC = '"abc"'
ABC_TYPED = f'"abc"^^<{XSD}decimal>'
METRICS = ["sum_credit", "avg_credit", "min_credit", "max_credit"]


def valued(tmp_path: Path, first: str, second: str = '"500.00"^^<' + XSD + "decimal>") -> tuple[Path, Path, Path]:
    return files(tmp_path, "FM", extra=credit("C1", first) + credit("C2", second))


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("bad", [DOUBLE, INTEGER, ABC, ABC_TYPED], ids=["double", "integer", "abc", "abc-typed"])
def test_a_value_outside_the_declared_type_is_refused(tmp_path: Path, metric: str, bad: str) -> None:
    result = execute_measure(*valued(tmp_path, bad), measure_read(metric, JAZZ_FAN), anchor=True)
    assert (result["status"], result["code"]) == ("refused", "invalid_measure_value"), result


@pytest.mark.parametrize("metric", ["sum_credit", "avg_credit"])
def test_a_member_with_two_values_is_refused_as_a_fan_out(tmp_path: Path, metric: str) -> None:
    paths = valued(tmp_path, '"10.00"^^<' + XSD + "decimal>")
    trig = next(path for path in tmp_path.iterdir() if path.suffix == ".trig")
    trig.write_text(
        trig.read_text().rstrip().removesuffix("}") + credit("C1", '"20.00"^^<' + XSD + "decimal>") + "\n}\n"
    )
    result = execute_measure(*paths, measure_read(metric, JAZZ_FAN), anchor=True)
    assert (result["status"], result["code"]) == ("refused", "fan_out_detected"), result


def test_a_min_over_a_member_with_two_values_is_not_refused(tmp_path: Path) -> None:
    """The documented gap: a MIN or MAX reads raw rows, so it carries no fan-out cell."""
    paths = valued(tmp_path, '"1000.00"^^<' + XSD + "decimal>")
    trig = next(path for path in tmp_path.iterdir() if path.suffix == ".trig")
    trig.write_text(
        trig.read_text().rstrip().removesuffix("}") + credit("C1", '"10.00"^^<' + XSD + "decimal>") + "\n}\n"
    )
    result = execute_measure(*paths, measure_read("min_credit", JAZZ_FAN), anchor=True)
    assert (result["status"], result["value"]) == ("ok", "10.00")


@pytest.mark.parametrize("metric", METRICS)
def test_well_typed_values_answer_with_the_value_checks_in_the_text(tmp_path: Path, metric: str) -> None:
    paths = valued(tmp_path, '"1000.00"^^<' + XSD + "decimal>")
    simple = execute_measure(*paths, measure_read(metric, JAZZ_FAN), anchor=True)
    exists = execute_measure(*paths, measure_read(metric, JAZZ_FAN))
    assert simple["status"] == "ok" and "?bad" in str(simple["query"])
    assert without_value(simple) == without_value(exists)

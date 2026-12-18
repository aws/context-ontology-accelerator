# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The anchor subquery: a selective AND segment narrows the starting members of an EXISTS-form read.

The answer is the same with the anchor on and off (it only narrows the starting members, DISTINCT keeps a member from
being reached twice); the rendered shape, the setting and the guard's one extra admitted form are pinned here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from measure_support import BLUES, ID, OPERA, interest, request, write_fixture
from test_measure_as_of import as_of_fixture
from test_measure_as_of import read as as_of_read
from test_measure_time import Q2

from coa_metric_graph.measure_compiler import (
    ANCHOR_SETTING,
    FLAT_SETTING,
    SIMPLE_SETTING,
    choose_anchor,
    constant_objects,
    walk_order,
)
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compile_measure, compile_query, compiled_query, execute_measure
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.query_firewall import check_final_query

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]

BUYERS = {"segment": "buyers"}
EXCLUDED_JAZZ = {**interest(), "polarity": "exclude"}
SCHEMA_TARGET = "https://example.test/fm/schema/target"
SCHEMA_SCORE = "https://example.test/fm/schema/score"
SCHEMA_PLACED = "https://example.test/fm/schema/placed"
OPENING = "{ SELECT DISTINCT ?member WHERE {"


@pytest.fixture(autouse=True)
def exists_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """The anchor belongs to the EXISTS form: AND-only reads otherwise go simple or flat."""
    monkeypatch.setenv(FLAT_SETTING, "false")
    monkeypatch.setenv(SIMPLE_SETTING, "false")


def answer(files: tuple[Path, Path, Path], read: dict[str, object], monkeypatch: pytest.MonkeyPatch, on: bool) -> dict:
    monkeypatch.setenv(ANCHOR_SETTING, "true" if on else "false")
    result = execute_measure(*files, read, anchor=True)
    return {key: value for key, value in result.items() if key != "query"}


def compiled(tmp_path: Path, read: dict[str, object], **fixture: object) -> MeasureCompiled:
    item = compile_measure(*write_fixture(tmp_path, **fixture), read, anchor=True)  # type: ignore[arg-type]
    assert isinstance(item, MeasureCompiled)
    return item


def assert_same_with_anchor(
    files: tuple[Path, Path, Path], read: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> dict:
    """The answer with the anchor on equals the answer with it off; returns it."""
    on, off = answer(files, read, monkeypatch, True), answer(files, read, monkeypatch, False)
    assert on == off
    return on


def anchor_of(item: MeasureCompiled) -> str:
    """The anchor line of the main GRAPH block."""
    return next(line for line in pattern_lines(item.query) if line.startswith(OPENING))


def pattern_lines(query: str) -> list[str]:
    """The lines of the main GRAPH block."""
    lines = query.split("\n")
    start = next(index for index, line in enumerate(lines) if line.startswith("  GRAPH "))
    return [line.strip() for line in lines[start + 1 : lines.index("  }", start)]]


# ---- equivalence: the same answers with the anchor on and off ----

SEGMENT_SETS = {
    "one": [interest()],
    "two-and": [interest(), BUYERS],
    "two-constant": [interest(), interest(OPERA)],
    "empty-cohort": [interest(BLUES), interest(OPERA)],
    "excluded": [BUYERS, EXCLUDED_JAZZ],
}
METRICS = ["order_count", "sum_amount", "avg_amount", "min_amount", "max_amount", "product_count", "member_count"]


@pytest.mark.parametrize("group_by", [None, "region"])
@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("segments", SEGMENT_SETS.values(), ids=SEGMENT_SETS)
def test_the_answers_are_the_same_with_the_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[dict[str, object]], metric: str,
    group_by: str | None,
) -> None:  # fmt: skip
    files = write_fixture(tmp_path)
    read = request(metric, *segments, group_by=group_by)
    assert assert_same_with_anchor(files, read, monkeypatch)["status"] in {"ok", "refused"}


@pytest.mark.parametrize("variant", ["FM", "SHARED_ORDER", "MULTI_REGION", "MISSING_REGION", "BNODE_MEMBER"])
@pytest.mark.parametrize("group_by", [None, "region"])
def test_refusals_and_edge_data_agree_with_the_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, group_by: str | None
) -> None:
    files = write_fixture(tmp_path, variant)
    for metric in ("sum_amount", "order_count", "member_count"):
        read = request(metric, interest(), BUYERS, group_by=group_by)
        assert_same_with_anchor(files, read, monkeypatch)


def test_a_member_the_anchored_segment_matches_twice_is_counted_and_summed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1 has two jazz affinities (i1, i2): the anchor subquery reaches C1 once, so no order is doubled."""
    files = write_fixture(tmp_path)
    for metric, expected in (("sum_amount", "180.00"), ("order_count", 4), ("member_count", 2)):
        read = request(metric, interest())
        assert assert_same_with_anchor(files, read, monkeypatch)["value"] == expected, metric
    both = request("member_count", interest(), BUYERS)  # the AND of two segments is their intersection
    assert assert_same_with_anchor(files, both, monkeypatch)["value"] == 2


MEMBERS_READS = {
    "one": [interest()],
    "and": [interest(), BUYERS],
    "or": [interest(), interest(OPERA)],
}


@pytest.mark.parametrize("kind", ["as-of", *MEMBERS_READS])
def test_as_of_and_members_reads_are_the_same_with_the_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    if kind == "as-of":
        files, read = as_of_fixture(tmp_path), {**as_of_read(Q2), "segments": [interest()]}
        monkeypatch.setenv(ANCHOR_SETTING, "true")
        item = compile_measure(*files, read, anchor=True)
        assert isinstance(item, MeasureCompiled) and OPENING in item.query
    else:
        files = write_fixture(tmp_path)
        read = {"segments": MEMBERS_READS[kind], "read": "members", "maxMembers": 10}
        read |= {"segmentLogic": "OR"} if kind == "or" else {}
    on = assert_same_with_anchor(files, read, monkeypatch)
    assert on["status"] == "ok" and (kind != "as-of" or on["value"] is not None)


def test_a_members_read_keeps_each_member_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = {"segments": [interest()], "read": "members", "maxMembers": 10}
    result = answer(write_fixture(tmp_path), read, monkeypatch, True)
    assert [member["value"] for member in result["members"]] == [ID + "C1", ID + "C2"]


# ---- shape: when the anchor is rendered ----


def test_an_and_read_with_a_constant_segment_starts_with_the_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ANCHOR_SETTING, raising=False)  # the default is on
    item = compiled(tmp_path, request("sum_amount", interest(), BUYERS))
    lines = pattern_lines(item.query)
    assert lines[0].startswith(OPENING) and lines[0].endswith("} }")
    assert lines[0] == item.spec.anchor_text
    assert "rdf-syntax-ns#type" in lines[1]  # the member class line follows, unchanged
    assert lines[0].count("?n_c0_v") >= 2 and "?c0_v" not in lines[0]
    assert item.query.count("FILTER EXISTS") == 1  # the anchor replaces its segment's EXISTS
    assert item.query.count("SELECT DISTINCT ?member") == 1
    check_final_query(item.query, item.source)


def test_the_anchor_is_the_condition_with_the_most_constants_and_the_first_on_a_tie(tmp_path: Path) -> None:
    mixed = compiled(tmp_path, request("order_count", BUYERS, interest()))
    assert mixed.spec.anchor == (1,) and "?n_c1_v" in mixed.spec.anchor_text
    tied = compiled(tmp_path, request("order_count", interest(), interest(OPERA)))
    assert tied.spec.anchor == (0,) and OPERA not in tied.spec.anchor_text


def test_a_grouped_read_anchors_the_main_side_and_each_totals_side_with_its_own_prefix(tmp_path: Path) -> None:
    query = compiled(tmp_path, request("sum_amount", interest(), group_by="region")).query
    assert query.count(OPENING) == 3
    assert all(f"?{prefix}n_c0_v" in query for prefix in ("", "t_", "a_"))
    assert "FILTER EXISTS" not in query


def test_a_member_count_with_an_exclusion_by_dimension_anchors_the_included_segment(tmp_path: Path) -> None:
    query = compiled(
        tmp_path, request("member_count", interest(), {**BUYERS, "polarity": "exclude"}, group_by="region")
    ).query
    assert query.count(OPENING) == 3 and "FILTER NOT EXISTS" in query


@pytest.mark.parametrize("group_by", [None, "region"])
def test_inline_member_counts_take_no_anchor(tmp_path: Path, group_by: str | None) -> None:
    query = compiled(tmp_path, request("member_count", interest(), group_by=group_by)).query
    if group_by is None:
        assert OPENING in query  # ungrouped member counts use the EXISTS form
    else:
        assert "EXISTS" not in query and "SELECT DISTINCT" not in query  # shared-member inline pattern


@pytest.mark.parametrize(
    "read",
    [
        request("sum_amount", BUYERS, EXCLUDED_JAZZ),
        request("sum_amount", BUYERS),
        request("sum_amount", interest(), BUYERS)
        | {"segments": [BUYERS], "segmentGroups": [{"logic": "OR", "segments": [interest(), interest(OPERA)]}]},
    ],
    ids=["constant-only-excluded", "no-constants", "bracketed-group"],
)
def test_no_anchor_for_excluded_only_bracketed_or_one_triple_segments(tmp_path: Path, read: dict[str, object]) -> None:
    item = compiled(tmp_path, read)
    assert item.spec.anchor == () and item.spec.anchor_text == ""
    assert "SELECT DISTINCT" not in item.query


def test_an_excluded_condition_is_never_the_anchor(tmp_path: Path) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), BUYERS))
    excluded = item.spec.model_copy(update={"excluded": (0,)})
    assert choose_anchor(item.spec, item.conditions) == (0,)
    assert choose_anchor(excluded, item.conditions) == ()  # the only constants are in the excluded segment
    only = item.spec.model_copy(update={"excluded": (0, 1)})
    assert choose_anchor(only, item.conditions) == ()


@pytest.mark.parametrize("value", ["false", "0", "no", "FALSE", " No "])
def test_the_setting_turns_the_anchor_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(ANCHOR_SETTING, value)
    item = compiled(tmp_path, request("sum_amount", interest()))
    assert item.spec.anchor == () and "SELECT DISTINCT" not in item.query


@pytest.mark.parametrize("value", ["true", "1", "yes", ""])
def test_any_other_setting_keeps_the_anchor_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(ANCHOR_SETTING, value)
    assert OPENING in compiled(tmp_path, request("sum_amount", interest())).query


# ---- guard: exactly one extra form, equal to the spec's anchor ----


def refusal(query: str, item: MeasureCompiled) -> tuple[str, str]:
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    return caught.value.payload.stage, caught.value.payload.code


READS = {
    "ungrouped": request("sum_amount", interest(), BUYERS),
    "grouped": request("sum_amount", interest(), BUYERS, group_by="region"),
    "count": request("order_count", interest()),
    "member-coverage": request("member_count", interest(), {**BUYERS, "polarity": "exclude"}, group_by="region"),
}


@pytest.mark.parametrize("name", READS)
def test_the_guard_admits_the_rendered_anchor(tmp_path: Path, name: str) -> None:
    item = compiled(tmp_path, READS[name])
    assert item.spec.anchor_text in item.query
    guard_measure_query(item.query, item.spec, item.source)


def body_of(item: MeasureCompiled) -> str:
    return item.spec.anchor_text[len(OPENING) : -len("} }")].strip()


def tampered(item: MeasureCompiled, anchor: str, name: str) -> str:
    """The query with every rendering of the spec's anchor replaced, in all sides (renamed by the totals prefix)."""
    text = item.spec.anchor_text
    out = item.query
    for prefix in ("", "t_", "a_"):
        original = text.replace("?n_", f"?{prefix}n_")
        if original in out:
            out = out.replace(original, anchor.replace("?n_", f"?{prefix}n_"))
    assert out != item.query, name
    return out


def variants(item: MeasureCompiled) -> dict[str, str]:
    body = body_of(item)
    return {
        "another predicate": f"{OPENING} {body.replace(SCHEMA_TARGET, SCHEMA_SCORE)} }} }}",
        "no DISTINCT": f"{{ SELECT ?member WHERE {{ {body} }} }}",
        "REDUCED": f"{{ SELECT REDUCED ?member WHERE {{ {body} }} }}",
        "extra projected variable": f"{{ SELECT DISTINCT ?member ?n_c0_v0 WHERE {{ {body} }} }}",
        "extra shared variable": f"{OPENING} {body} ?member <{SCHEMA_PLACED}> ?f . }} }}",
        "shared value variable": f"{OPENING} {body} ?q <{SCHEMA_SCORE}> ?v . }} }}",
        "LIMIT inside": f"{OPENING} {body} }} LIMIT 5 }}",
        "ORDER BY inside": f"{OPENING} {body} }} ORDER BY ?member }}",
        "GROUP BY inside": f"{OPENING} {body} }} GROUP BY ?member }}",
        "nested subquery": f"{OPENING} {{ SELECT DISTINCT ?member WHERE {{ {body} }} }} }} }}",
        "a second subquery beside": f"{item.spec.anchor_text} {item.spec.anchor_text}",
        "unrelated body": f"{OPENING} ?member <{SCHEMA_PLACED}> ?n_c0_v0 . }} }}",
        "an extra triple": f"{OPENING} {body} ?member <{SCHEMA_PLACED}> ?n_c0_v9 . }} }}",
        "another graph": f"{OPENING} GRAPH <https://example.test/other> {{ {body} }} }} }}",
        "nested EXISTS": f"{OPENING} {body} FILTER EXISTS {{ ?member <{SCHEMA_PLACED}> ?n_c0_v8 }} }} }}",
        "VALUES": f"{OPENING} {body} VALUES ?n_c0_v7 {{ 1 }} }} }}",
    }


@pytest.mark.parametrize("name", READS)
def test_the_guard_refuses_every_tampered_anchor(tmp_path: Path, name: str) -> None:
    item = compiled(tmp_path, READS[name])
    for label, anchor in variants(item).items():
        stage, code = refusal(tampered(item, anchor, label), item)
        expected = "graph_scope" if label == "another graph" else "final_query_shape"
        assert (stage, code) == ("guard", expected), label


def test_a_tampered_totals_anchor_is_refused_though_the_main_side_is_intact(tmp_path: Path) -> None:
    item = compiled(tmp_path, READS["grouped"])
    totals = item.spec.anchor_text.replace("?n_", "?t_n_")
    query = item.query.replace(totals, totals.replace(SCHEMA_TARGET, SCHEMA_SCORE))
    assert query != item.query and refusal(query, item) == ("guard", "final_query_shape")


@pytest.mark.parametrize("name", ["ungrouped", "grouped", "member-coverage"])
def test_a_missing_anchor_is_refused(tmp_path: Path, name: str) -> None:
    item = compiled(tmp_path, READS[name])
    query = item.query
    for prefix in ("", "t_", "a_", "m_"):
        query = re.sub(re.escape(item.spec.anchor_text.replace("?n_", f"?{prefix}n_")) + r"\s", "", query)
    assert query != item.query and refusal(query, item) == ("guard", "final_query_shape")


@pytest.mark.parametrize("name", ["ungrouped", "grouped"])
def test_an_anchor_the_spec_does_not_register_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    anchored = compiled(tmp_path / "on", READS[name])
    monkeypatch.setenv(ANCHOR_SETTING, "false")
    plain = compiled(tmp_path / "off", READS[name])
    assert plain.spec.anchor_text == ""
    assert refusal(anchored.query, plain) == ("guard", "final_query_shape")


def test_an_anchor_over_the_wrong_condition_is_refused(tmp_path: Path) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA)))
    other = item.spec.model_copy(update={"anchor_text": item.spec.anchor_text.replace(ID + "jazz", OPERA)})
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(item.query, other, item.source)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "final_query_shape")


def test_the_members_guard_refuses_a_tampered_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_metric_graph import measure_members

    seen: list[str] = []
    real = measure_members.guard_filtered_members

    def spy(query: str, spec: object, source: object, *, limit: int) -> None:
        seen.append(query)
        real(query, spec, source, limit=limit)  # type: ignore[arg-type]

    monkeypatch.setattr(measure_members, "guard_filtered_members", spy)
    files = write_fixture(tmp_path)
    read = {"segments": [interest()], "read": "members", "maxMembers": 10}
    monkeypatch.setenv(ANCHOR_SETTING, "true")
    item = measure_members.compile_filtered_members(*files, read, 10, True)
    assert OPENING in seen[0] and "LIMIT 11" in seen[0]
    for label, text in (
        ("predicate", seen[0].replace(SCHEMA_TARGET, SCHEMA_SCORE, 1)),
        ("limit", seen[0].replace(" } }\n", " } LIMIT 3 }\n", 1)),
    ):
        assert text != seen[0], label
        with pytest.raises(AdmissionError) as caught:
            measure_members.guard_filtered_members(text, item.spec, item.source, limit=11)
        assert caught.value.payload.code == "final_query_shape", label
    excluded = item.spec.model_copy(update={"excluded": (0,)})  # the query as rendered, its anchor now illegal
    with pytest.raises(AdmissionError, match="The anchor is not a condition every member satisfies"):
        measure_members.guard_filtered_members(seen[0], excluded, item.source, limit=11)


# ---- routing: only a read the remote engine answers is anchored ----


LOCAL_READS = {
    "ungrouped": request("sum_amount", interest()),
    "grouped": request("sum_amount", interest(), group_by="region"),
    "coverage": request("member_count", interest(), EXCLUDED_JAZZ, group_by="region"),
    "members": {"segments": [interest()], "read": "members", "maxMembers": 10},
}


@pytest.mark.parametrize("name", sorted(LOCAL_READS))
def test_a_local_read_is_never_anchored(tmp_path: Path, name: str) -> None:
    """RDFLib evaluates the anchor's join as a nested loop: the local dataset gets the plain query."""
    files = write_fixture(tmp_path)
    assert OPENING in compiled_query(*files, LOCAL_READS[name], anchor=True).query  # the remote engine's form
    assert OPENING not in compile_query(*files, LOCAL_READS[name])["query"]
    assert OPENING not in str(execute_measure(*files, LOCAL_READS[name]).get("query", ""))


def test_a_local_as_of_read_is_never_anchored(tmp_path: Path) -> None:
    files = as_of_fixture(tmp_path)
    read = {**as_of_read(Q2), "segments": [interest()]}
    assert OPENING not in compile_query(*files, read)["query"]


@pytest.mark.parametrize("name", ["ungrouped", "members"])
def test_a_read_with_an_engine_asks_for_the_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    from coa_metric_graph import measure_runtime

    asked: list[object] = []

    def spy(*args: object, **kwargs: object) -> object:
        asked.append(kwargs["anchor"])
        raise AdmissionError("execution", "deadline_exhausted", "stop before the engine")

    monkeypatch.setattr(measure_runtime, "compile_measure", spy)
    monkeypatch.setattr(measure_runtime, "compile_members", spy)
    execute_measure(*write_fixture(tmp_path), LOCAL_READS[name], engine=object())  # type: ignore[arg-type]
    assert asked == [True]


@pytest.mark.parametrize(("setting", "anchored"), [(None, True), ("false", False)])
def test_the_deployed_compile_is_anchored_unless_the_setting_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None, anchored: bool
) -> None:
    from test_compile_query import _NeverSends

    from coa_metric_graph import deployed

    if setting is None:
        monkeypatch.delenv(ANCHOR_SETTING, raising=False)
    else:
        monkeypatch.setenv(ANCHOR_SETTING, setting)
    for read in (LOCAL_READS["ungrouped"], LOCAL_READS["members"]):
        compiled = deployed.compile_graph(*write_fixture(tmp_path), read, executor=_NeverSends())
        assert compiled["status"] == "ok" and (OPENING in compiled["query"]) is anchored


def test_the_service_registers_no_rdflib_hook() -> None:
    """The local-engine fix is test-only (local_graph_fix): importing the metric Lambda's route registers nothing."""
    import subprocess
    import sys

    check = (
        "import coa_metric_graph.deployed; from rdflib.plugins.sparql import CUSTOM_EVALS; print(sorted(CUSTOM_EVALS))"
    )
    assert subprocess.run([sys.executable, "-c", check], capture_output=True, text=True, check=True).stdout == "[]\n"


# ---- walk order: the anchor starts at its constant, joined as written on Neptune ----


def test_the_anchor_starts_at_the_segment_s_constant(tmp_path: Path) -> None:
    """interest() is authored member-first; the anchor, in place of its EXISTS, is walked from its constant target."""
    item = compiled(tmp_path, request("sum_amount", interest()))
    anchor = anchor_of(item)
    assert anchor.index(f"<{SCHEMA_TARGET}>") < anchor.index("?member <")
    assert "FILTER EXISTS" not in item.query


def _with_body(condition: object, triples: list[tuple[str, str, str]]) -> object:
    from coa_metric_graph.models import Body, Term, Triple

    def term(text: str) -> Term:
        return Term(kind="variable", value=text[1:]) if text.startswith("?") else Term(kind="iri", value=text)

    body = Body(triples=tuple(Triple(subject=term(s), predicate=term(p), object=term(o)) for s, p, o in triples),
                filters=())  # fmt: skip
    metric = condition.metric.model_copy(update={"body": body, "member": "m"})  # type: ignore[attr-defined]
    return condition.model_copy(update={"metric": metric, "values": ()})  # type: ignore[attr-defined]


def test_the_walk_takes_attributes_of_bound_nodes_before_walking_back_to_the_member(tmp_path: Path) -> None:
    """The soccer-fan shape, authored member-first: measured on Neptune 110 s (timeout) as written, 6 s walked."""
    authored = [("?m", "nFemale", "?f"), ("?m", "nChildren", "?c"), ("?m", "maps", "?h"),
                ("?h", "hasGenre", "?a"), ("?a", "forGenre", "urn:sports"), ("?a", "score", "?s")]  # fmt: skip
    base = compiled(tmp_path, request("sum_amount", interest())).conditions[0]
    walked = walk_order(_with_body(base, authored))  # type: ignore[arg-type]
    assert [t.predicate.value for t in walked.metric.body.triples] == [
        "forGenre", "score", "hasGenre", "maps", "nFemale", "nChildren"
    ]  # fmt: skip


@pytest.mark.parametrize(
    "authored",
    [
        [("?m", "p", "?x"), ("?x", "q", "?y")],  # no constant object: as authored
        [
            ("?m", "http://www.w3.org/1999/02/22-rdf-syntax-ns#type", "urn:C"),
            ("?m", "p", "?x"),
        ],  # a class narrows nothing
    ],
)
def test_without_a_constant_the_body_keeps_its_order(tmp_path: Path, authored: list[tuple[str, str, str]]) -> None:
    base = compiled(tmp_path, request("sum_amount", interest())).conditions[0]
    condition = _with_body(base, authored)
    assert walk_order(condition) == condition  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("read", "joined", "ordered"),
    [
        (request("sum_amount", interest()), True, True),
        (request("sum_amount", BUYERS), False, False),
        (request("sum_amount", BUYERS, interest()) | {"segmentLogic": "OR"}, True, False),  # a branch without constant
    ],
    ids=["constant-anchor", "no-anchor", "unselective-anchor"],
)
def test_neptune_is_sent_written_order_only_when_the_anchor_starts_at_a_constant(
    tmp_path: Path, read: dict[str, object], joined: bool, ordered: bool
) -> None:
    from urllib.parse import parse_qs

    from coa_metric_graph.deployed import evaluate_graph
    from coa_metric_graph.neptune_executor import HttpResponse, NeptuneExecutor

    sent: list[str] = []

    def http(url: str, body: bytes, headers: object, timeout: float) -> HttpResponse:
        sent.append(parse_qs(body.decode("ascii"))["query"][0])
        return HttpResponse(500, b'{"code": "InternalFailureException"}')

    run = NeptuneExecutor(endpoint="https://n.example:8182", region="us-west-2", http=http,
                          signer=lambda url, body, headers: dict(headers))  # fmt: skip
    evaluate_graph(*write_fixture(tmp_path), read, executor=run)
    assert len(sent) == 1 and ("joinOrder" in sent[0]) is ordered and (OPENING in sent[0]) is joined


def test_the_walk_keeps_every_triple_of_a_disconnected_body_or_a_duplicate(tmp_path: Path) -> None:
    authored = [("?m", "p", "?x"), ("?x", "k", "urn:K"), ("?m", "p", "?x"), ("urn:S", "q", "urn:O"), ("?y", "r", "?z")]
    base = compiled(tmp_path, request("sum_amount", interest())).conditions[0]
    walked = walk_order(_with_body(base, authored))  # type: ignore[arg-type]
    triples = walked.metric.body.triples
    assert sorted(map(repr, triples)) == sorted(map(repr, _with_body(base, authored).metric.body.triples))  # type: ignore[attr-defined]
    assert [t.predicate.value for t in triples[:3]] == ["k", "p", "p"]  # from the constant, then its links


def test_a_bound_parameter_does_not_connect_two_triples(tmp_path: Path) -> None:
    """A parameter renders as a constant: two triples sharing only it are not joined on it."""
    from coa_metric_graph.measure_compiler import triple_variables
    from coa_metric_graph.models import Term, Triple

    triple = Triple(subject=Term(kind="variable", value="m"), predicate=Term(kind="iri", value="p"),
                    object=Term(kind="variable", value="target"))  # fmt: skip
    assert triple_variables(triple, frozenset({"target"})) == {"m"}
    assert triple_variables(triple, frozenset()) == {"m", "target"}


# ---- OR: the caller's OR group anchored as one UNION ----

OR_METRICS = ["order_count", "sum_amount", "avg_amount", "min_amount", "max_amount", "product_count", "member_count"]
OR_SETS = {
    "jazz-or-opera": [interest(), interest(OPERA)],
    "jazz-or-blues": [interest(), interest(BLUES)],
    "three": [interest(), interest(OPERA), interest(BLUES)],
}


@pytest.mark.parametrize("group_by", [None, "region"])
@pytest.mark.parametrize("metric", OR_METRICS)
@pytest.mark.parametrize("segments", OR_SETS.values(), ids=OR_SETS)
def test_an_or_read_answers_the_same_with_the_union_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[dict[str, object]], metric: str,
    group_by: str | None,
) -> None:  # fmt: skip
    files = write_fixture(tmp_path)
    read = request(metric, *segments, group_by=group_by) | {"segmentLogic": "OR"}
    assert assert_same_with_anchor(files, read, monkeypatch)["status"] in {"ok", "refused"}


def test_an_or_group_is_anchored_as_one_union_of_walked_branches(tmp_path: Path) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA)) | {"segmentLogic": "OR"})
    assert item.spec.anchor == (0, 1)
    anchor = anchor_of(item)
    first, second = anchor.split(" UNION ")
    assert "?n_c0_" in first and "?n_c1_" in second and "opera" in second
    assert first.index(f"<{SCHEMA_TARGET}>") < first.index("?member <")  # each branch walked from its constant


@pytest.mark.parametrize(
    "tamper",
    [
        lambda q: re.sub(r" UNION \{ [^}]*\}", "", q, count=1),  # a branch dropped
        lambda q: q.replace("/id/opera>", "/id/blues>", 1),  # another constant in a branch
        lambda q: q.replace(
            f"<{SCHEMA_TARGET}> <https://example.test/fm/id/opera>",
            f"<{SCHEMA_SCORE}> <https://example.test/fm/id/opera>",
            1,
        ),  # another predicate
    ],
    ids=["dropped-branch", "other-constant", "other-predicate"],
)
def test_the_guard_refuses_a_tampered_union_anchor(tmp_path: Path, tamper: object) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA)) | {"segmentLogic": "OR"})
    text = tamper(item.query)  # type: ignore[operator]
    assert text != item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(text, item.spec, item.source)
    assert caught.value.payload.code == "final_query_shape"


def test_a_union_anchor_where_the_spec_registers_none_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = request("sum_amount", interest(), interest(OPERA)) | {"segmentLogic": "OR"}
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    anchored = compiled(tmp_path / "on", read)
    monkeypatch.setenv(ANCHOR_SETTING, "false")
    plain = compiled(tmp_path / "off", read)
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(anchored.query, plain.spec, plain.source)
    assert caught.value.payload.code == "final_query_shape"


def test_an_or_read_with_a_mandatory_segment_answers_the_same_and_anchors_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The metric's mandatory member filter stays AND-ed after the caller's OR group (exists_lines)."""
    from test_measure_filters import fixture as filters_fixture
    from test_measure_filters import read as filters_read

    files = filters_fixture(tmp_path, "FILTERS")
    for group_by in ("", "region"):
        read = filters_read("revenue", interest(), interest(OPERA), group_by=group_by) | {"segmentLogic": "OR"}
        on, off = answer(files, read, monkeypatch, True), answer(files, read, monkeypatch, False)
        assert on == off, group_by
    monkeypatch.setenv(ANCHOR_SETTING, "true")
    item = compile_measure(*files, filters_read("revenue", interest(), interest(OPERA)) | {"segmentLogic": "OR"},
                           anchor=True)  # fmt: skip
    assert isinstance(item, MeasureCompiled)
    assert item.spec.anchor == (2,)  # the mandatory condition ties the OR branches, and the AND-ed one wins a tie


def test_an_or_grouped_member_count_is_anchored_by_its_union(tmp_path: Path) -> None:
    """OR cannot inline on the member (member_lines), so its EXISTS form gets the union anchor on all 3 sides."""
    item = compiled(tmp_path, request("member_count", interest(), interest(OPERA), group_by="region")
                    | {"segmentLogic": "OR"})  # fmt: skip
    assert item.spec.anchor == (0, 1) and item.query.count(OPENING) == 3


THREE_OR = request("sum_amount", interest(), interest(OPERA), interest(BLUES)) | {"segmentLogic": "OR"}


def test_a_three_branch_union_anchor_passes_reordered_and_refuses_a_dropped_branch(tmp_path: Path) -> None:
    item = compiled(tmp_path, THREE_OR)
    anchor = anchor_of(item)
    inner = anchor[len(OPENING) : -len(" } }")].strip()
    first, second, third = inner.split(" UNION ")
    reordered = item.query.replace(inner, " UNION ".join([third, first, second]), 1)
    guard_measure_query(reordered, item.spec, item.source)  # UNION is commutative: admitted
    dropped = item.query.replace(inner, " UNION ".join([first, second]), 1)
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(dropped, item.spec, item.source)
    assert caught.value.payload.code == "final_query_shape"


@pytest.mark.parametrize("group_by", [None, "region"])
def test_a_union_injected_beside_the_anchor_is_refused(tmp_path: Path, group_by: str | None) -> None:
    """Union anchors admit the UNION operator; a UNION anywhere else in the pattern is still refused."""
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA), group_by=group_by)
                    | {"segmentLogic": "OR"})  # fmt: skip
    marker = f"?member <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <{ID.rsplit('/id/', 1)[0]}/schema/Customer> ."
    assert marker in item.query
    injected = item.query.replace(marker, f"{{ {marker} }} UNION {{ {marker} }}", 1)
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(injected, item.spec, item.source)
    assert caught.value.payload.code in {"final_query_shape", "invalid_query"}


def constants_body(count: int) -> list[tuple[str, str, str]]:
    """A connected body with ``count`` constant-object triples."""
    return [("?m", "p", "?x"), *(("?x", f"q{index}", f"urn:K{index}") for index in range(count))]


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ((2, 2, 1), (0, 1)),  # the mandatory condition has fewer constants than every OR branch: the group wins
        ((3, 2, 1), (0, 1)),
        ((2, 2, 2), (2,)),  # a tie goes to the mandatory condition
        ((1, 2, 3), (2,)),  # the mandatory condition is narrower than the weakest branch
        ((2, 3, 2), (2,)),  # it matches the weakest branch: kept
        ((2, 2, 0), (0, 1)),  # nothing mandatory to anchor on
        ((0, 2, 1), (2,)),  # a branch without a constant forbids the group
        ((0, 2, 0), (0, 1)),  # the one-triple mandatory condition is cheap as EXISTS: the group is anchored
    ],
)
def test_choose_anchor_takes_the_or_group_only_when_it_is_narrower_than_the_mandatory_condition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: tuple[int, int, int], expected: tuple[int, ...]
) -> None:
    monkeypatch.delenv(ANCHOR_SETTING, raising=False)
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA), BUYERS))
    spec = item.spec.model_copy(update={"segment_logic": "OR", "segment_group": 2})
    conditions = tuple(
        _with_body(condition, constants_body(count)) for condition, count in zip(item.conditions, counts, strict=True)
    )
    assert [constant_objects(condition) for condition in conditions] == list(counts)  # type: ignore[arg-type]
    assert choose_anchor(spec, conditions) == expected  # type: ignore[arg-type]


def test_choose_anchor_returns_nothing_when_the_setting_is_off_or_the_read_is_bracketed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA)) | {"segmentLogic": "OR"})
    assert choose_anchor(item.spec, item.conditions) == (0, 1)
    assert choose_anchor(item.spec.model_copy(update={"segment_groups": ((0, 1),)}), item.conditions) == ()
    monkeypatch.setenv(ANCHOR_SETTING, "false")
    assert choose_anchor(item.spec, item.conditions) == ()


def test_an_excluded_or_branch_forbids_the_union_and_the_mandatory_condition_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ANCHOR_SETTING, raising=False)
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA), BUYERS))
    spec = item.spec.model_copy(update={"segment_logic": "OR", "segment_group": 2, "excluded": (1,)})
    conditions = tuple(
        _with_body(condition, constants_body(count))
        for condition, count in zip(item.conditions, (2, 2, 1), strict=True)
    )
    assert choose_anchor(spec, conditions) == (2,)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "ordered"), [(None, True), ("false", False), ("0", False), ("no", False), ("true", True)]
)
def test_the_join_order_setting_leaves_an_anchored_read_to_the_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None, ordered: bool
) -> None:
    """METRIC_GRAPH_JOIN_ORDER turns off only the hint: the read keeps its anchor."""
    from coa_metric_graph.neptune_executor import JOIN_ORDER_SETTING, with_join_order

    if value is None:
        monkeypatch.delenv(JOIN_ORDER_SETTING, raising=False)
    else:
        monkeypatch.setenv(JOIN_ORDER_SETTING, value)
    item = compiled(tmp_path, request("sum_amount", interest()))
    assert item.spec.anchor  # the compiled spec carries the anchor the executor decides from
    sent = with_join_order(item.query, anchored=bool(item.spec.anchor))
    assert OPENING in sent and ("joinOrder" in sent) is ordered


# ---- guard: the spec's anchor itself must be one the compiler may choose ----

AND_READ = request("sum_amount", interest(), interest(OPERA))
OR_PAIR = AND_READ | {"segmentLogic": "OR"}


@pytest.mark.parametrize(
    ("read", "update"),
    [
        (AND_READ, {"excluded": (0,)}),  # an excluded condition as the anchor
        (OR_PAIR, {"excluded": (1,)}),  # the OR group with an excluded branch
        (AND_READ, {"segment_logic": "OR", "segment_group": 2}),  # one branch of an OR group
        (AND_READ, {"segment_groups": (("OR", (0, 1)),)}),  # beside bracketed groups
        (AND_READ, {"anchor": (5,)}),  # no such condition
        (AND_READ, {"counts": (0,)}),  # a count threshold, which a member with no facts may meet
    ],
    ids=["excluded", "or-group-with-exclusion", "part-of-or-group", "bracketed-groups", "out-of-range", "count"],
)
def test_the_guard_refuses_a_spec_whose_anchor_is_not_legal(
    tmp_path: Path, read: dict[str, object], update: dict[str, object]
) -> None:
    """The query matches the spec's anchor text, but that anchor would drop members the read must count."""
    item = compiled(tmp_path, read)
    assert item.spec.anchor  # anchored as compiled, and admitted as compiled
    guard_measure_query(item.query, item.spec, item.source)
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(item.query, item.spec.model_copy(update=update), item.source)
    assert (caught.value.payload.code, caught.value.payload.message) == (
        "final_query_shape",
        "The anchor is not a condition every member satisfies",
    )

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The anchor subquery: a selective AND segment narrows the starting members of an EXISTS-form read.

The answer is the same with the anchor on and off (it only narrows the starting members, DISTINCT keeps a member from
being reached twice); the rendered shape, the setting and the guard's one extra admitted form are pinned here.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from measure_support import BLUES, CUSTOMER, ID, OPERA, RDF_TYPE, interest, request, write_fixture
from test_compile_query import _NeverSends
from test_measure_as_of import as_of_fixture
from test_measure_as_of import read as as_of_read
from test_measure_filters import fixture as filters_fixture
from test_measure_filters import read as filters_read
from test_measure_time import Q2

from coa_metric_graph import deployed, measure_members, measure_runtime
from coa_metric_graph.deployed import evaluate_graph
from coa_metric_graph.measure_compiler import (
    ANCHOR_SETTING,
    anchor_branches,
    anchor_choice,
    constant_objects,
    triple_variables,
    walk_order,
)
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compile_measure, compile_query, compiled_query, execute_measure
from coa_metric_graph.models import AdmissionError, Body, Term, Triple
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneExecutor
from coa_metric_graph.query_firewall import check_final_query

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]

BUYERS = {"segment": "buyers"}
EXCLUDED_JAZZ = {**interest(), "polarity": "exclude"}
SCHEMA_TARGET = "https://example.test/fm/schema/target"
SCHEMA_SCORE = "https://example.test/fm/schema/score"
SCHEMA_PLACED = "https://example.test/fm/schema/placed"
OPENING = "{ SELECT DISTINCT ?member WHERE {"
OR = {"segmentLogic": "OR"}


def answer(files: tuple[Path, Path, Path], read: dict[str, object], monkeypatch: pytest.MonkeyPatch, on: bool) -> dict:
    monkeypatch.setenv(ANCHOR_SETTING, "true" if on else "false")
    result = execute_measure(*files, read, anchor=True)
    return {key: value for key, value in result.items() if key != "query"}


def same_on_and_off(files: tuple[Path, Path, Path], read: dict[str, object], monkeypatch: pytest.MonkeyPatch) -> dict:
    on, off = answer(files, read, monkeypatch, True), answer(files, read, monkeypatch, False)
    assert on == off
    assert on["status"] in {"ok", "refused"}
    return on


def compiled(tmp_path: Path, read: dict[str, object]) -> MeasureCompiled:
    item = compile_measure(*write_fixture(tmp_path), read, anchor=True)
    assert isinstance(item, MeasureCompiled)
    return item


def pattern_lines(query: str) -> list[str]:
    """The lines of the main GRAPH block."""
    lines = query.split("\n")
    start = next(index for index, line in enumerate(lines) if line.startswith("  GRAPH "))
    return [line.strip() for line in lines[start + 1 : lines.index("  }", start)]]


def anchor_line(item: MeasureCompiled) -> str:
    return next(line for line in pattern_lines(item.query) if line.startswith(OPENING))


def refusal(query: str, item: MeasureCompiled, spec: object | None = None) -> tuple[str, str]:
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, spec or item.spec, item.source)  # type: ignore[arg-type]
    return caught.value.payload.stage, caught.value.payload.code


# ---- equivalence: the same answers with the anchor on and off ----

SEGMENT_SETS = {
    "one": ([interest()], {}),
    "two-and": ([interest(), BUYERS], {}),
    "two-constant": ([interest(), interest(OPERA)], {}),
    "empty-cohort": ([interest(BLUES), interest(OPERA)], {}),
    "excluded": ([BUYERS, EXCLUDED_JAZZ], {}),
    "or-jazz-or-opera": ([interest(), interest(OPERA)], OR),
    "or-jazz-or-blues": ([interest(), interest(BLUES)], OR),
    "or-three": ([interest(), interest(OPERA), interest(BLUES)], OR),
}
METRICS = ["order_count", "sum_amount", "avg_amount", "min_amount", "max_amount", "product_count", "member_count"]


@pytest.mark.parametrize("group_by", [None, "region"])
@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize(("segments", "logic"), SEGMENT_SETS.values(), ids=SEGMENT_SETS)
def test_the_answers_are_the_same_with_the_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[dict[str, object]], logic: dict[str, str],
    metric: str, group_by: str | None,
) -> None:  # fmt: skip
    read = request(metric, *segments, group_by=group_by) | logic
    same_on_and_off(write_fixture(tmp_path), read, monkeypatch)


@pytest.mark.parametrize("variant", ["FM", "SHARED_ORDER", "MULTI_REGION", "MISSING_REGION", "BNODE_MEMBER"])
@pytest.mark.parametrize("group_by", [None, "region"])
def test_refusals_and_edge_data_agree_with_the_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, group_by: str | None
) -> None:
    files = write_fixture(tmp_path, variant)
    for metric in ("sum_amount", "order_count", "member_count"):
        same_on_and_off(files, request(metric, interest(), BUYERS, group_by=group_by), monkeypatch)


def test_a_member_the_anchored_segment_matches_twice_is_counted_and_summed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1 has two jazz affinities (i1, i2): the anchor subquery reaches C1 once, so no order is doubled."""
    files = write_fixture(tmp_path)
    for metric, expected in (("sum_amount", "180.00"), ("order_count", 4), ("member_count", 2)):
        assert same_on_and_off(files, request(metric, interest()), monkeypatch)["value"] == expected, metric
    assert same_on_and_off(files, request("member_count", interest(), BUYERS), monkeypatch)["value"] == 2


def test_the_as_of_read_is_the_same_with_the_anchor_on_and_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = as_of_fixture(tmp_path)
    read = {**as_of_read(Q2), "segments": [interest()]}
    monkeypatch.setenv(ANCHOR_SETTING, "true")
    item = compile_measure(*files, read, anchor=True)
    assert isinstance(item, MeasureCompiled) and OPENING in item.query
    on = same_on_and_off(files, read, monkeypatch)
    assert on["status"] == "ok" and on["value"] is not None


@pytest.mark.parametrize(
    ("segments", "logic"),
    [([interest()], {}), ([interest(), BUYERS], {}), ([interest(), interest(OPERA)], {}),
     ([interest(), interest(OPERA)], OR)],
    ids=["one", "two-and", "two-constant", "or"],
)  # fmt: skip
def test_a_members_read_is_the_same_with_the_anchor_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[dict[str, object]], logic: dict[str, str]
) -> None:
    read = {"segments": segments, "read": "members", "maxMembers": 10} | logic
    result = same_on_and_off(write_fixture(tmp_path), read, monkeypatch)
    assert result["status"] == "ok"
    if len(segments) == 1:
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
    assert item.query.count("FILTER EXISTS") == 2  # the anchored segment's own EXISTS stays
    assert item.query.count("SELECT DISTINCT ?member") == 1
    check_final_query(item.query, item.source)


def test_the_anchor_is_the_condition_with_the_most_constants_and_the_first_on_a_tie(tmp_path: Path) -> None:
    mixed = compiled(tmp_path, request("order_count", BUYERS, interest()))
    assert mixed.spec.anchor_index == 1 and "?n_c1_v" in mixed.spec.anchor_text
    tied = compiled(tmp_path, request("order_count", interest(), interest(OPERA)))
    assert tied.spec.anchor_index == 0 and OPERA not in tied.spec.anchor_text


def test_a_grouped_read_anchors_the_main_side_and_each_totals_side_with_its_own_prefix(tmp_path: Path) -> None:
    query = compiled(tmp_path, request("sum_amount", interest(), group_by="region")).query
    assert query.count(OPENING) == 3
    assert all(f"?{prefix}n_c0_v" in query for prefix in ("", "t_", "a_"))
    assert query.count("FILTER EXISTS") == 3


def test_a_member_count_with_an_exclusion_by_dimension_anchors_the_included_segment(tmp_path: Path) -> None:
    read = request("member_count", interest(), {**BUYERS, "polarity": "exclude"}, group_by="region")
    query = compiled(tmp_path, read).query
    assert query.count(OPENING) == 3 and "FILTER NOT EXISTS" in query


def test_a_selective_single_member_count_uses_one_traversal_on_the_remote_path(tmp_path: Path) -> None:
    files = write_fixture(tmp_path)
    read = request("member_count", interest())
    remote = compile_measure(*files, read, anchor=True)
    local = compile_measure(*files, read, anchor=False)
    assert isinstance(remote, MeasureCompiled) and isinstance(local, MeasureCompiled)
    assert OPENING not in remote.query and "FILTER EXISTS" not in remote.query
    assert remote.query.count(f"<{SCHEMA_TARGET}>") == 1
    assert "COUNT(DISTINCT ?bad)" in remote.query
    assert "FILTER EXISTS" in local.query and "COUNT(DISTINCT ?bad)" not in local.query


def test_a_single_member_count_respects_the_remote_anchor_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ANCHOR_SETTING, "false")
    read = request("member_count", interest())
    assert "FILTER EXISTS" in compiled(tmp_path, read).query


def test_an_unselective_single_member_count_keeps_exists(tmp_path: Path) -> None:
    assert "FILTER EXISTS" in compiled(tmp_path, request("member_count", BUYERS)).query


def test_a_grouped_inline_member_count_takes_no_anchor(tmp_path: Path) -> None:
    query = compiled(tmp_path, request("member_count", interest(), group_by="region")).query
    assert "EXISTS" not in query and "SELECT DISTINCT" not in query  # shared-member inline pattern


@pytest.mark.parametrize(
    "read",
    [
        request("sum_amount", BUYERS, EXCLUDED_JAZZ),
        request("sum_amount", BUYERS),
        request("sum_amount", interest(), BUYERS)
        | {"segments": [BUYERS], "segmentGroups": [{"logic": "OR", "segments": [interest(), interest(OPERA)]}]},
        request("sum_amount", interest()) | OR | {"segments": [BUYERS, interest()]},
    ],
    ids=["constant-only-excluded", "no-constants", "bracketed-group", "or-branch-without-constant"],
)
def test_no_anchor_for_or_excluded_only_groups_or_segments_without_constants(
    tmp_path: Path, read: dict[str, object]
) -> None:
    item = compiled(tmp_path, read)
    assert item.spec.anchor_index is None and item.spec.anchor_text == ""
    assert "SELECT DISTINCT" not in item.query


def test_an_excluded_condition_is_never_the_anchor(tmp_path: Path) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), BUYERS))
    assert anchor_choice(item.spec, item.conditions) == 0
    for excluded in ((0,), (0, 1)):  # (0,): the only constants are in the excluded segment
        assert anchor_choice(item.spec.model_copy(update={"excluded": excluded}), item.conditions) is None


@pytest.mark.parametrize(
    ("value", "enabled"),
    [(v, False) for v in ("false", "0", "no", "FALSE", " No ")] + [(v, True) for v in ("true", "1", "yes", "")],
)
def test_anchor_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, enabled: bool) -> None:
    monkeypatch.setenv(ANCHOR_SETTING, value)
    item = compiled(tmp_path, request("sum_amount", interest()))
    assert (item.spec.anchor_index is not None) is enabled
    assert (OPENING in item.query) is enabled


# ---- guard: exactly one extra form, equal to the spec's anchor ----

READS = {
    "ungrouped": request("sum_amount", interest(), BUYERS),
    "grouped": request("sum_amount", interest(), BUYERS, group_by="region"),
    "count": request("order_count", interest()),
    "member-coverage": request("member_count", interest(), {**BUYERS, "polarity": "exclude"}, group_by="region"),
}


def tampered(item: MeasureCompiled, anchor: str) -> str:
    """The query with every rendering of the spec's anchor replaced, in all sides (renamed by the totals prefix)."""
    out = item.query
    for prefix in ("", "t_", "a_"):
        original = item.spec.anchor_text.replace("?n_", f"?{prefix}n_")
        out = out.replace(original, anchor.replace("?n_", f"?{prefix}n_"))
    assert out != item.query
    return out


TAMPERED_ANCHORS: dict[str, Callable[[str, str], str]] = {
    "another predicate": lambda body, _: f"{OPENING} {body.replace(SCHEMA_TARGET, SCHEMA_SCORE)} }} }}",
    "no DISTINCT": lambda body, _: f"{{ SELECT ?member WHERE {{ {body} }} }}",
    "REDUCED": lambda body, _: f"{{ SELECT REDUCED ?member WHERE {{ {body} }} }}",
    "extra projected variable": lambda body, _: f"{{ SELECT DISTINCT ?member ?n_c0_v0 WHERE {{ {body} }} }}",
    "extra shared variable": lambda body, _: f"{OPENING} {body} ?member <{SCHEMA_PLACED}> ?f . }} }}",
    "shared value variable": lambda body, _: f"{OPENING} {body} ?q <{SCHEMA_SCORE}> ?v . }} }}",
    "LIMIT inside": lambda body, _: f"{OPENING} {body} }} LIMIT 5 }}",
    "ORDER BY inside": lambda body, _: f"{OPENING} {body} }} ORDER BY ?member }}",
    "GROUP BY inside": lambda body, _: f"{OPENING} {body} }} GROUP BY ?member }}",
    "nested subquery": lambda body, _: f"{OPENING} {{ SELECT DISTINCT ?member WHERE {{ {body} }} }} }} }}",
    "a second subquery beside": lambda _, text: f"{text} {text}",
    "unrelated body": lambda *_: f"{OPENING} ?member <{SCHEMA_PLACED}> ?n_c0_v0 . }} }}",
    "an extra triple": lambda body, _: f"{OPENING} {body} ?member <{SCHEMA_PLACED}> ?n_c0_v9 . }} }}",
    "another graph": lambda body, _: f"{OPENING} GRAPH <https://example.test/other> {{ {body} }} }} }}",
    "nested EXISTS": lambda body, _: f"{OPENING} {body} FILTER EXISTS {{ ?member <{SCHEMA_PLACED}> ?n_c0_v8 }} }} }}",
    "VALUES": lambda body, _: f"{OPENING} {body} VALUES ?n_c0_v7 {{ 1 }} }} }}",
}


@pytest.mark.parametrize("label", TAMPERED_ANCHORS)
@pytest.mark.parametrize("name", READS)
def test_the_guard_refuses_every_tampered_anchor(tmp_path: Path, name: str, label: str) -> None:
    item = compiled(tmp_path, READS[name])
    body = item.spec.anchor_text[len(OPENING) : -len("} }")].strip()
    query = tampered(item, TAMPERED_ANCHORS[label](body, item.spec.anchor_text))
    assert refusal(query, item) == ("guard", "graph_scope" if label == "another graph" else "final_query_shape")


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


@pytest.mark.parametrize(
    "read",
    [READS["ungrouped"], READS["grouped"], request("sum_amount", interest(), interest(OPERA)) | OR],
    ids=["ungrouped", "grouped", "union"],
)
def test_an_anchor_the_spec_does_not_register_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict[str, object]
) -> None:
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    anchored = compiled(tmp_path / "on", read)
    monkeypatch.setenv(ANCHOR_SETTING, "false")
    plain = compiled(tmp_path / "off", read)
    assert plain.spec.anchor_text == ""
    assert refusal(anchored.query, plain) == ("guard", "final_query_shape")


def test_an_anchor_over_the_wrong_condition_is_refused(tmp_path: Path) -> None:
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA)))
    other = item.spec.model_copy(update={"anchor_text": item.spec.anchor_text.replace(ID + "jazz", OPERA)})
    assert refusal(item.query, item, other) == ("guard", "final_query_shape")


def test_single_segment_members_need_only_the_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = write_fixture(tmp_path)
    read = {"segments": [interest()], "read": "members", "maxMembers": 2}
    monkeypatch.setenv(ANCHOR_SETTING, "true")
    item = measure_members.compile_filtered_members(*files, read, 2, True)
    assert item.query.count(SCHEMA_TARGET) == 1 and "FILTER EXISTS" not in item.query
    assert "GROUP BY ?member\nLIMIT 3" in item.query
    result = same_on_and_off(files, read, monkeypatch)
    assert result["members"] == [{"kind": "RDF_IRI", "value": ID + name} for name in ("C1", "C2")]
    overflow = same_on_and_off(files, {**read, "maxMembers": 1}, monkeypatch)
    assert overflow["code"] == "row_limit"


def test_compound_members_keep_their_segment_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ANCHOR_SETTING, "true")
    read = {"segments": [interest(), interest(OPERA)], "read": "members", "maxMembers": 10}
    item = measure_members.compile_filtered_members(*write_fixture(tmp_path), read, 10, True)
    assert OPENING in item.query and item.query.count("FILTER EXISTS") == 2


def test_the_members_guard_refuses_a_tampered_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real = measure_members.guard_filtered_members

    def spy(query: str, spec: object, source: object, *, limit: int) -> None:
        seen.append(query)
        real(query, spec, source, limit=limit)  # type: ignore[arg-type]

    monkeypatch.setattr(measure_members, "guard_filtered_members", spy)
    read = {"segments": [interest()], "read": "members", "maxMembers": 10}
    monkeypatch.setenv(ANCHOR_SETTING, "true")
    item = measure_members.compile_filtered_members(*write_fixture(tmp_path), read, 10, True)
    assert OPENING in seen[0] and "LIMIT 11" in seen[0]
    for label, text in (
        ("predicate", seen[0].replace(SCHEMA_TARGET, SCHEMA_SCORE, 1)),
        ("limit", seen[0].replace(" } }\n", " } LIMIT 3 }\n", 1)),
        ("missing", seen[0].replace(item.spec.anchor_text, "")),
    ):
        assert text != seen[0], label
        with pytest.raises(AdmissionError) as caught:
            measure_members.guard_filtered_members(text, item.spec, item.source, limit=11)
        assert caught.value.payload.code == "final_query_shape", label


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
    assert OPENING not in execute_measure(*files, LOCAL_READS[name])["query"]


def test_a_local_as_of_read_is_never_anchored(tmp_path: Path) -> None:
    read = {**as_of_read(Q2), "segments": [interest()]}
    assert OPENING not in compile_query(*as_of_fixture(tmp_path), read)["query"]


@pytest.mark.parametrize("name", ["ungrouped", "members"])
def test_a_read_with_an_engine_asks_for_the_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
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
    if setting is None:
        monkeypatch.delenv(ANCHOR_SETTING, raising=False)
    else:
        monkeypatch.setenv(ANCHOR_SETTING, setting)
    for read in (LOCAL_READS["ungrouped"], LOCAL_READS["members"]):
        result = deployed.compile_graph(*write_fixture(tmp_path), read, executor=_NeverSends())
        assert result["status"] == "ok" and (OPENING in result["query"]) is anchored


def test_the_service_registers_no_rdflib_hook() -> None:
    check = (
        "import coa_metric_graph.deployed; from rdflib.plugins.sparql import CUSTOM_EVALS; print(sorted(CUSTOM_EVALS))"
    )
    assert subprocess.run([sys.executable, "-c", check], capture_output=True, text=True, check=True).stdout == "[]\n"


# ---- walk order: the anchor starts at its constant, joined as written on Neptune ----


def test_the_anchor_starts_at_the_segment_s_constant(tmp_path: Path) -> None:
    """interest() is authored member-first; the anchor is walked from its constant target, the EXISTS is unchanged."""
    item = compiled(tmp_path, request("sum_amount", interest()))
    anchor = anchor_line(item)
    assert anchor.index(f"<{SCHEMA_TARGET}>") < anchor.index("?member <")
    exists = next(line for line in pattern_lines(item.query) if line.startswith("FILTER EXISTS"))
    assert exists.index("?member <") < exists.index(f"<{SCHEMA_TARGET}>")


def term(text: str) -> Term:
    return Term(kind="variable", value=text[1:]) if text.startswith("?") else Term(kind="iri", value=text)


def with_body(tmp_path: Path, triples: list[tuple[str, str, str]]) -> object:
    condition = compiled(tmp_path, request("sum_amount", interest())).conditions[0]
    body = Body(triples=tuple(Triple(subject=term(s), predicate=term(p), object=term(o)) for s, p, o in triples),
                filters=())  # fmt: skip
    metric = condition.metric.model_copy(update={"body": body, "member": "m"})  # type: ignore[attr-defined]
    return condition.model_copy(update={"metric": metric, "values": ()})  # type: ignore[attr-defined]


def walked_predicates(tmp_path: Path, triples: list[tuple[str, str, str]]) -> list[str]:
    return [t.predicate.value for t in walk_order(with_body(tmp_path, triples)).metric.body.triples]  # type: ignore[arg-type]


def test_the_walk_takes_attributes_of_bound_nodes_before_walking_back_to_the_member(tmp_path: Path) -> None:
    """The soccer-mom shape, authored member-first: measured on Neptune 110 s (timeout) as written, 6 s walked."""
    authored = [("?m", "femaleCount", "?f"), ("?m", "childCount", "?c"), ("?m", "maps", "?h"),
                ("?h", "hasGenre", "?a"), ("?a", "aboutGenre", "urn:sports"), ("?a", "score", "?s")]  # fmt: skip
    assert walked_predicates(tmp_path, authored) == [
        "aboutGenre",
        "score",
        "hasGenre",
        "maps",
        "femaleCount",
        "childCount",
    ]


@pytest.mark.parametrize(
    "authored",
    [
        [("?m", "p", "?x"), ("?x", "q", "?y")],
        [("?m", RDF_TYPE, "urn:C"), ("?m", "p", "?x")],
    ],
    ids=["no-constant-object", "a-class-narrows-nothing"],
)
def test_without_a_constant_the_body_keeps_its_order(tmp_path: Path, authored: list[tuple[str, str, str]]) -> None:
    condition = with_body(tmp_path, authored)
    assert walk_order(condition) == condition  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("read", "ordered"),
    [(request("sum_amount", interest()), True), (request("sum_amount", interest(), BUYERS) | OR, False)],
)
def test_neptune_is_sent_written_order_only_for_an_anchored_read(
    tmp_path: Path, read: dict[str, object], ordered: bool
) -> None:
    sent: list[str] = []

    def http(url: str, body: bytes, headers: object, timeout: float) -> HttpResponse:
        sent.append(parse_qs(body.decode("ascii"))["query"][0])
        return HttpResponse(500, b'{"code": "InternalFailureException"}')

    run = NeptuneExecutor(endpoint="https://n.example:8182", region="us-west-2", http=http,
                          signer=lambda url, body, headers: dict(headers))  # fmt: skip
    evaluate_graph(*write_fixture(tmp_path), read, executor=run)
    assert len(sent) == 1 and ("joinOrder" in sent[0]) is ordered and (OPENING in sent[0]) is ordered


def test_the_walk_keeps_every_triple_of_a_disconnected_body_or_a_duplicate(tmp_path: Path) -> None:
    authored = [("?m", "p", "?x"), ("?x", "k", "urn:K"), ("?m", "p", "?x"), ("urn:S", "q", "urn:O"), ("?y", "r", "?z")]
    condition = with_body(tmp_path, authored)
    triples = walk_order(condition).metric.body.triples  # type: ignore[arg-type]
    assert sorted(map(repr, triples)) == sorted(map(repr, condition.metric.body.triples))  # type: ignore[attr-defined]
    assert [t.predicate.value for t in triples[:3]] == ["k", "p", "p"]  # from the constant, then its links


def test_a_bound_parameter_does_not_connect_two_triples() -> None:
    """A parameter renders as a constant: two triples sharing only it are not joined on it."""
    triple = Triple(subject=term("?m"), predicate=term("p"), object=term("?target"))
    assert triple_variables(triple, frozenset({"target"})) == {"m"}
    assert triple_variables(triple) == {"m", "target"}


# ---- OR: the caller's OR group anchored as one UNION ----

JAZZ_OR_OPERA = request("sum_amount", interest(), interest(OPERA)) | OR
THREE_OR = request("sum_amount", interest(), interest(OPERA), interest(BLUES)) | OR


def test_an_or_group_is_anchored_as_one_union_of_walked_branches(tmp_path: Path) -> None:
    item = compiled(tmp_path, JAZZ_OR_OPERA)
    assert item.spec.anchor_index is None and item.spec.anchor_branches == (0, 1)
    first, second = anchor_line(item).split(" UNION ")
    assert "?n_c0_" in first and "?n_c1_" in second and "opera" in second
    assert first.index(f"<{SCHEMA_TARGET}>") < first.index("?member <")  # each branch walked from its constant


@pytest.mark.parametrize(
    "tamper",
    [
        lambda q: re.sub(r" UNION \{ [^}]*\}", "", q, count=1),
        lambda q: q.replace("/id/opera>", "/id/blues>", 1),
        lambda q: q.replace(f"<{SCHEMA_TARGET}> <{OPERA}>", f"<{SCHEMA_SCORE}> <{OPERA}>", 1),
    ],
    ids=["dropped-branch", "other-constant", "other-predicate"],
)
def test_the_guard_refuses_a_tampered_union_anchor(tmp_path: Path, tamper: Callable[[str], str]) -> None:
    item = compiled(tmp_path, JAZZ_OR_OPERA)
    text = tamper(item.query)
    assert text != item.query and refusal(text, item)[1] == "final_query_shape"


def test_an_or_read_with_a_mandatory_segment_answers_the_same_and_anchors_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The metric's mandatory member filter stays AND-ed after the caller's OR group (exists_lines)."""
    files = filters_fixture(tmp_path, "FILTERS")
    for group_by in ("", "region"):
        read = filters_read("revenue", interest(), interest(OPERA), group_by=group_by) | OR
        same_on_and_off(files, read, monkeypatch)
        monkeypatch.setenv(ANCHOR_SETTING, "true")
        item = compile_measure(*files, read, anchor=True)
        assert isinstance(item, MeasureCompiled)
        assert not (item.spec.anchor_branches and item.spec.anchor_index is not None)
        if item.spec.anchor_text:
            assert item.spec.anchor_branches or item.spec.anchor_index is not None


def test_an_or_grouped_member_count_is_anchored_by_its_union(tmp_path: Path) -> None:
    """OR cannot inline on the member (member_lines), so its EXISTS form gets the union anchor on all 3 sides."""
    item = compiled(tmp_path, request("member_count", interest(), interest(OPERA), group_by="region") | OR)
    assert item.spec.anchor_branches == (0, 1) and item.query.count(OPENING) == 3


def test_a_three_branch_union_anchor_passes_reordered_and_refuses_a_dropped_branch(tmp_path: Path) -> None:
    item = compiled(tmp_path, THREE_OR)
    inner = anchor_line(item)[len(OPENING) : -len(" } }")].strip()
    first, second, third = inner.split(" UNION ")
    reordered = item.query.replace(inner, " UNION ".join([third, first, second]), 1)
    guard_measure_query(reordered, item.spec, item.source)  # UNION is commutative: admitted
    dropped = item.query.replace(inner, " UNION ".join([first, second]), 1)
    assert refusal(dropped, item)[1] == "final_query_shape"


@pytest.mark.parametrize("group_by", [None, "region"])
def test_a_union_injected_beside_the_anchor_is_refused(tmp_path: Path, group_by: str | None) -> None:
    """Union anchors admit the UNION operator; a UNION anywhere else in the pattern is still refused."""
    item = compiled(tmp_path, request("sum_amount", interest(), interest(OPERA), group_by=group_by) | OR)
    marker = f"?member <{RDF_TYPE}> <{CUSTOMER}> ."
    assert marker in item.query
    injected = item.query.replace(marker, f"{{ {marker} }} UNION {{ {marker} }}", 1)
    assert refusal(injected, item)[1] in {"final_query_shape", "invalid_query"}


def test_a_selective_or_group_wins_over_a_weaker_mandatory_condition(tmp_path: Path) -> None:
    item = compiled(tmp_path, THREE_OR)
    assert item.spec.anchor_branches == (0, 1, 2)
    assert anchor_branches(item.spec, item.conditions) == (0, 1, 2)
    assert min(constant_objects(item.conditions[index]) for index in (0, 1, 2)) >= 1

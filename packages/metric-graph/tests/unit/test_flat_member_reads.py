# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The flat form of an engine member count or members read whose segments are all AND-ed and included.

One group: the segments inline on ?member (the anchored one first, walked from its constant), the class last, with
no subquery and no FILTER EXISTS, so Neptune can answer it on DFE (measured on a large cluster: 102 s -> 23 s for an
anchored segment, 172 s -> 21 s for a numeric one, a timeout -> 5 s for the whole class). The answers equal the EXISTS
form's, duplicates and untyped members included; every other read keeps its text. It is reached with
METRIC_GRAPH_SIMPLE_READS off: the simple form wins when that setting is on.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from measure_support import CUSTOMER, ID, OPERA, RDF_TYPE, SCHEMA, XSD, interest, write_fixture

from coa_metric_graph.measure_compiler import FLAT_SETTING, SIMPLE_SETTING
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_members import compile_members, guard_filtered_members
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import answer_measure_rows, compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.neptune_executor import (
    NEPTUNE_HINTS,
    HttpResponse,
    NeptuneExecutor,
    timed,
    without_query_hints,
)
from coa_metric_graph.remote_engine import GuardedQuery

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]


@pytest.fixture(autouse=True)
def flat_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests pin the flat DFE form, which the simple form (test_simple_graph_reads) supersedes when it is on."""
    monkeypatch.setenv(SIMPLE_SETTING, "false")


NUMBER = {"type": "number", "default": 0.5, "minimum": 0, "maximum": 1}
HIGH_SCORE = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "high_score",
    "body": f"?member <{SCHEMA}affinity> ?helper .\n?helper <{SCHEMA}score> ?score .\nFILTER (?score > ?minimum)",
    "parameters": {"minimum": {**NUMBER, "binding": {"kind": "literal", "datatype": XSD + "decimal"}}},
}
EVERYONE = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "everyone",
    "body": f"?member <{RDF_TYPE}> <{CUSTOMER}> .",
    "parameters": {},
}
JAZZ_FAN = {"segment": "interested_in", "params": {"topic": ID + "jazz", "threshold": 0.5}}
HIGH = {"segment": "high_score", "params": {"minimum": 0.55}}
BUYERS = {"segment": "buyers"}
TYPE_LINE = f"?member <{RDF_TYPE}> <{CUSTOMER}> ."
# Z is not of the class but matches every segment; C1 matches the jazz and score segments through two affinities.
UNTYPED = f"<{ID}Z> <{SCHEMA}affinity> <{ID}i9> ; <{SCHEMA}placed> <{ID}O99> . <{ID}i9> <{SCHEMA}target> <{ID}jazz> ; "
UNTYPED += f'<{SCHEMA}score> "0.95"^^<{XSD}decimal> .'


def files(tmp_path: Path, untyped: bool = True) -> tuple[Path, Path, Path]:
    found = write_fixture(tmp_path, extra_segments=(HIGH_SCORE, EVERYONE))
    if untyped:
        trig = Path(str(next(path for path in tmp_path.iterdir() if path.suffix == ".trig")))
        text = trig.read_text()
        trig.write_text(text[: text.rindex("}")] + UNTYPED + "\n}\n")
    return found


def count_read(*segments: dict[str, object], **extra: object) -> dict[str, object]:
    return {"segments": list(segments), "metrics": ["member_count"], **extra}


def members_read(*segments: dict[str, object]) -> dict[str, object]:
    return {"segments": list(segments), "read": "members", "maxMembers": 10}


def compiled(paths: tuple[Path, Path, Path], read: dict[str, object]) -> MeasureCompiled:
    item = compile_measure(*paths, read, anchor=True)
    assert isinstance(item, MeasureCompiled)
    return item


def pattern(query: str) -> list[str]:
    lines = query.split("\n")
    start = next(index for index, line in enumerate(lines) if line.startswith("  GRAPH "))
    return [line.strip() for line in lines[start + 1 : lines.index("  }", start)]]


def assert_flat(item: MeasureCompiled) -> list[str]:
    lines = pattern(item.query)
    assert item.spec.flat and not item.spec.anchor
    assert "EXISTS" not in item.query and "SELECT DISTINCT" not in item.query and lines[-1] == TYPE_LINE
    assert lines.count(TYPE_LINE) == 1
    return lines


# ---- the emitted text ----


def test_one_anchored_segment_starts_from_its_constant_and_ends_with_the_class(tmp_path: Path) -> None:
    item = compiled(files(tmp_path), count_read(JAZZ_FAN))
    lines = assert_flat(item)
    head = "SELECT (COUNT(DISTINCT ?member) AS ?count) (SUM(IF(isIRI(?member), 0, 1)) AS ?invalid) WHERE {"
    assert item.query.startswith(head)
    assert lines[0] == f"?c0_v0 <{SCHEMA}target> <{ID}jazz> ." and item.query.endswith("LIMIT 1")
    assert any(line.startswith("FILTER (isNumeric(?c0_v2) && ?c0_v2 >= ") for line in lines)


def test_one_unanchored_numeric_segment_leads_with_its_triples(tmp_path: Path) -> None:
    lines = assert_flat(compiled(files(tmp_path), count_read(HIGH)))
    assert lines[0] == f"?member <{SCHEMA}affinity> ?c0_v0 ." and len(lines) == 4


def test_two_and_ed_segments_share_only_the_member_and_the_anchored_one_leads(tmp_path: Path) -> None:
    lines = assert_flat(compiled(files(tmp_path), count_read(BUYERS, JAZZ_FAN)))
    assert lines[0] == f"?c0_v0 <{SCHEMA}target> <{ID}jazz> ."  # the second segment, walked from its constant
    assert lines[-2].startswith(f"?member <{SCHEMA}placed> ?c1_v")


ORDERS = {
    "anchored-and-unanchored": (BUYERS, JAZZ_FAN),
    "class-and-numeric": ({"segment": "everyone"}, HIGH),
    "three": (HIGH, {"segment": "everyone"}, JAZZ_FAN),
}


@pytest.mark.parametrize("name", ORDERS)
def test_the_text_does_not_depend_on_the_request_order(tmp_path: Path, name: str) -> None:
    paths, segments = files(tmp_path), ORDERS[name]
    texts = {compiled(paths, count_read(*order)).query for order in (segments, tuple(reversed(segments)))}
    assert len(texts) == 1


def test_a_segment_of_the_class_never_leads(tmp_path: Path) -> None:
    """The class line from the segment's own body would start a class-wide scan under joinOrder "Ordered"."""
    paths = files(tmp_path)
    for order in (({"segment": "everyone"}, HIGH), (HIGH, {"segment": "everyone"})):
        lines = assert_flat(compiled(paths, count_read(*order)))
        assert lines[0] == f"?member <{SCHEMA}affinity> ?c0_v0 ." and len(lines) == 4


def test_with_anchoring_off_the_segments_stay_as_authored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_metric_graph.measure_compiler import ANCHOR_SETTING

    monkeypatch.setenv(ANCHOR_SETTING, "false")
    lines = assert_flat(compiled(files(tmp_path), count_read(BUYERS, JAZZ_FAN)))
    assert lines[0].startswith(f"?member <{SCHEMA}placed> ?c0_v")
    assert lines[1] == f"?member <{SCHEMA}affinity> ?c1_v0 ."  # the body as written, not walked from its constant


def test_a_typed_blank_member_refuses_as_the_exists_form_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = write_fixture(tmp_path, "BNODE_MEMBER")
    assert compiled(paths, count_read(interest())).spec.flat
    for read in (count_read(interest()), members_read(interest())):
        flat = execute_measure(*paths, read, anchor=True)
        monkeypatch.setenv(FLAT_SETTING, "false")
        exists = execute_measure(*paths, read, anchor=True)
        monkeypatch.delenv(FLAT_SETTING)
        assert flat["status"] == "refused" and flat["code"] == "invalid_member"
        assert {k: v for k, v in flat.items() if k != "query"} == {k: v for k, v in exists.items() if k != "query"}


def test_a_segment_of_the_class_itself_is_the_class_alone(tmp_path: Path) -> None:
    assert assert_flat(compiled(files(tmp_path), count_read({"segment": "everyone"}))) == [TYPE_LINE]


def test_a_members_read_takes_the_same_group(tmp_path: Path) -> None:
    paths = files(tmp_path)
    item, _ = compile_members(*paths[:2], members_read(JAZZ_FAN, BUYERS), paths[2], anchor=True)
    assert isinstance(item, MeasureCompiled)
    assert_flat(item)
    assert item.query.endswith("GROUP BY ?member\nORDER BY ASC(isIRI(?member)) ?member LIMIT 11")


UNCHANGED = {
    "or": count_read(interest(), interest(OPERA), segmentLogic="OR"),
    "exclude": count_read(BUYERS, {**interest(), "polarity": "exclude"}),
    "group-by": {**count_read(interest()), "groupBy": [{"field": "region"}]},
    "sum": {"segments": [interest()], "metrics": ["sum_amount"]},
    "order-count": {"segments": [interest()], "metrics": ["order_count"]},
}


@pytest.mark.parametrize("name", UNCHANGED)
def test_every_other_read_keeps_its_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    paths = files(tmp_path)
    on = compile_measure(*paths, UNCHANGED[name], anchor=True)
    monkeypatch.setenv(FLAT_SETTING, "false")
    off = compile_measure(*paths, UNCHANGED[name], anchor=True)
    assert on.query == off.query and not on.spec.flat  # type: ignore[union-attr]


@pytest.mark.parametrize("value", ["false", "0", "no"])
def test_the_setting_off_keeps_the_anchored_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(FLAT_SETTING, value)
    item = compiled(files(tmp_path), count_read(JAZZ_FAN))
    assert not item.spec.flat and item.spec.anchor == (0,) and "SELECT DISTINCT ?member" in item.query
    assert "FILTER EXISTS" not in item.query


def test_a_local_read_keeps_the_exists_form(tmp_path: Path) -> None:
    item = compile_measure(*files(tmp_path), count_read(JAZZ_FAN))
    assert isinstance(item, MeasureCompiled) and not item.spec.flat and "FILTER EXISTS" in item.query


# ---- the same answers ----

READS = {
    "anchored": (JAZZ_FAN,),
    "numeric": (HIGH,),
    "two": (JAZZ_FAN, BUYERS),
    "three": (HIGH, BUYERS, JAZZ_FAN),
    "class": ({"segment": "everyone"},),
    "empty": (JAZZ_FAN, {"segment": "interested_in", "params": {"topic": ID + "opera"}}),
}


@pytest.mark.parametrize("name", READS)
@pytest.mark.parametrize("read", [count_read, members_read])
def test_the_flat_and_exists_forms_answer_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, read: object
) -> None:
    """Duplicates (C1 through two affinities) are counted once and Z, not of the class, is never a member."""
    paths, request = files(tmp_path), read(*READS[name])  # type: ignore[operator]
    flat = execute_measure(*paths, request, anchor=True)
    monkeypatch.setenv(FLAT_SETTING, "false")
    exists = execute_measure(*paths, request, anchor=True)
    local = execute_measure(*paths, request)
    assert flat["status"] == "ok" and "EXISTS" not in str(flat["query"]) and flat["query"] != exists["query"]
    answer = {key: value for key, value in flat.items() if key != "query"}
    assert answer == {key: value for key, value in exists.items() if key != "query"}
    assert answer == {key: value for key, value in local.items() if key != "query"}
    assert f"{ID}Z" not in str(answer)


def test_a_member_reached_twice_is_counted_once(tmp_path: Path) -> None:
    """C1 has jazz affinities of 0.9 and 0.6; C2 one of 0.8; Z (untyped) one of 0.95."""
    assert execute_measure(*files(tmp_path), count_read(JAZZ_FAN), anchor=True)["value"] == 2
    members = execute_measure(*files(tmp_path), members_read(JAZZ_FAN), anchor=True)["members"]
    assert [item["value"] for item in members] == [f"{ID}C1", f"{ID}C2"]  # type: ignore[index]


# ---- the guard admits the flat form only for the spec it belongs to ----


def test_the_guard_refuses_a_flat_text_for_a_spec_that_is_not_flat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = files(tmp_path)
    flat = compiled(paths, count_read(JAZZ_FAN))
    monkeypatch.setenv(FLAT_SETTING, "false")
    exists = compiled(paths, count_read(JAZZ_FAN))
    with pytest.raises(AdmissionError) as error:
        guard_measure_query(flat.query, exists.spec, flat.source)
    assert error.value.payload.code == "final_query_shape"


def test_the_guard_refuses_a_flat_spec_for_an_excluding_read(tmp_path: Path) -> None:
    item = compiled(files(tmp_path), count_read(JAZZ_FAN, BUYERS))
    spec = item.spec.model_copy(update={"excluded": (1,)})
    with pytest.raises(AdmissionError) as error:
        guard_measure_query(item.query, spec, item.source)
    assert error.value.payload.code == "final_query_shape"


@pytest.mark.parametrize(
    "edit",
    [
        lambda query: query.replace(TYPE_LINE, ""),  # the class dropped
        lambda query: query.replace(f"<{ID}jazz>", f"<{ID}opera>"),  # another constant
        lambda query: query.replace(f"    {TYPE_LINE}", f"    ?member <{SCHEMA}placed> ?extra .\n    {TYPE_LINE}"),
        lambda query: query.replace("COUNT(DISTINCT ?member)", "COUNT(?member)"),
    ],
)
def test_the_guard_refuses_a_flat_text_that_differs_from_the_spec(tmp_path: Path, edit: object) -> None:
    item = compiled(files(tmp_path), count_read(JAZZ_FAN))
    changed = edit(item.query)  # type: ignore[operator]
    assert changed != item.query
    with pytest.raises(AdmissionError):
        guard_measure_query(changed, item.spec, item.source)


def test_the_members_guard_refuses_a_flat_text_without_the_class(tmp_path: Path) -> None:
    paths = files(tmp_path)
    item, _ = compile_members(*paths[:2], members_read(JAZZ_FAN), paths[2], anchor=True)
    assert isinstance(item, MeasureCompiled)
    with pytest.raises(AdmissionError):
        guard_filtered_members(item.query.replace(TYPE_LINE, ""), item.spec, item.source, limit=11)


# ---- Neptune is told to use DFE and the written order ----


class Recorder:
    """An engine that records the guarded query it is handed and answers an empty result."""

    row_cap = 10

    def __init__(self) -> None:
        self.sent: list[GuardedQuery] = []

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        self.sent.append(query)
        return b'{"head": {"vars": ["count", "invalid"]}, "results": {"bindings": []}}'


@pytest.mark.parametrize(("setting", "flat"), [("true", True), ("false", False)])
def test_a_flat_read_is_sent_with_dfe_and_the_written_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, flat: bool
) -> None:
    monkeypatch.setenv(FLAT_SETTING, setting)
    item = compiled(files(tmp_path), count_read(HIGH))  # no constant: joined unordered, so only the flat form orders it
    engine = Recorder()
    answer_measure_rows(item, None, engine)  # type: ignore[arg-type]
    (sent,) = engine.sent
    assert (sent.dfe, sent.anchored) == (flat, flat)


@pytest.mark.parametrize(("setting", "flat"), [("true", True), ("false", False)])
def test_a_read_is_posted_to_neptune_with_its_hints_and_dfe_only_when_flat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, flat: bool
) -> None:
    monkeypatch.setenv(FLAT_SETTING, setting)
    item = compiled(files(tmp_path), count_read(HIGH))
    engine = Recorder()
    answer_measure_rows(item, None, engine)  # type: ignore[arg-type]
    (sent,) = engine.sent
    posted: list[bytes] = []

    def http(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        posted.append(body)
        return HttpResponse(200, b'{"head": {"vars": []}, "results": {"bindings": []}}')

    NeptuneExecutor(
        endpoint="https://db.example:8182", region="us-east-1", http=http, signer=lambda u, b, h: dict(h)
    ).select(sent, 12)
    (text,) = parse_qs(posted[0].decode("ascii"))["query"]
    assert "queryTimeout" in text
    assert ("joinOrder" in text, f"<{NEPTUNE_HINTS}useDFE> true" in text) == (flat, flat)


def test_the_dfe_hint_leads_the_outer_group_and_strips_like_the_others() -> None:
    text = "SELECT (COUNT(DISTINCT ?member) AS ?count) WHERE { GRAPH <http://g> { ?member <http://p> ?v } } LIMIT 1"
    sent = timed(text, 1000, anchored=True, dfe=True)
    head = sent.split("GRAPH")[0]
    assert f"<{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}useDFE> true ." in head and "joinOrder" in head
    assert " ".join(without_query_hints(sent).split()) == " ".join(text.split())
    assert "useDFE" not in timed(text, 1000, anchored=True, dfe=False)


def test_the_deployed_route_compiles_the_flat_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_compile_query import _NeverSends

    from coa_metric_graph import deployed

    monkeypatch.delenv(FLAT_SETTING, raising=False)
    for read in (count_read(JAZZ_FAN), members_read(JAZZ_FAN)):
        compiled = deployed.compile_graph(*files(tmp_path), read, executor=_NeverSends())
        query = str(compiled["query"])
        assert compiled["status"] == "ok" and "EXISTS" not in query and pattern(query)[-1] == TYPE_LINE, read

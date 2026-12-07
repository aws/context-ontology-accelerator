# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the committed-run view that lexical-graph readers filter by."""

from __future__ import annotations

import itertools
import re
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_common.run_visibility import (
    OPENSEARCH_SOURCE_METADATA,
    RunVisibility,
    SourceInventoryUnavailable,
    VisibilityStatus,
    build_run_visibility,
    cypher_predicate,
    opensearch_filter,
    query_source_items,
    resolve_run_visibility,
)
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

NS = "6b5a626f-d915-4216-b5ea-d3c7140ef71e"
SRC_A = "4c3e4ba1-6a0f-4a49-8d52-abd6b42e2b22"
SRC_B = "0d0e8f3a-1b2c-4d5e-8f90-a1b2c3d4e5f6"
SRC_C = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"
SRC_D = "5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7a8b"
RUN_A1 = "11111111-1111-4111-8111-111111111111"
RUN_A2 = "22222222-2222-4222-8222-222222222222"
RUN_C1 = "33333333-3333-4333-8333-333333333333"
RUN_D1 = "44444444-4444-4444-8444-444444444444"


def _doc(source_id: str, *, status: str = "COMPLETED", committed: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "SK": f"SRC#{source_id}",
        "sourceId": source_id,
        "sourceType": "DOCUMENTS",
        "status": status,
    }
    if committed is not None:
        item["committedRunId"] = committed
    return item


# ── building the view ────────────────────────────────────────────────────


def test_build_run_visibility_committed_and_legacy_sources_select_their_rows() -> None:
    view = build_run_visibility([_doc(SRC_A, committed=RUN_A1), _doc(SRC_B)])

    assert view.status is VisibilityStatus.AVAILABLE
    assert view.committed_run_ids == {RUN_A1}
    assert view.legacy_source_ids == {SRC_B}
    assert view.committed_run_of(SRC_A) == RUN_A1
    assert view.committed_run_of(SRC_B) is None


@pytest.mark.parametrize("status", ["SCANNING_KG_BUILD", "STOPPING", "SCAN_FAILED"])
def test_build_run_visibility_active_status_keeps_the_committed_run(status: str) -> None:
    # A rescan in progress, a stop in progress and a failed rescan leave the
    # committed run in place; only deletion hides a source.
    assert build_run_visibility([_doc(SRC_A, status=status, committed=RUN_A1)]).committed_run_ids == {RUN_A1}


def test_build_run_visibility_missing_status_keeps_the_committed_run() -> None:
    view = build_run_visibility([_without(_doc(SRC_A, committed=RUN_A1), "status")])

    assert view.status is VisibilityStatus.AVAILABLE
    assert view.committed_run_of(SRC_A) == RUN_A1


@pytest.mark.parametrize("status", ["DELETING", "DELETE_FAILED"])
def test_build_run_visibility_source_being_deleted_is_hidden(status: str) -> None:
    view = build_run_visibility([_doc(SRC_A, status=status, committed=RUN_A1), _doc(SRC_B)])

    assert view.committed_run_ids == frozenset()
    assert view.legacy_source_ids == {SRC_B}
    assert view.deleting_source_ids == {SRC_A}


def test_build_run_visibility_database_sources_are_ignored() -> None:
    database = {"sourceId": SRC_C, "sourceType": "DATABASE", "status": "APPROVED"}

    assert build_run_visibility([database]).status is VisibilityStatus.NO_DOCUMENT_SOURCES


def test_build_run_visibility_no_selectable_source_has_no_predicate() -> None:
    assert build_run_visibility([]).status is VisibilityStatus.NO_DOCUMENT_SOURCES
    only_deleting = build_run_visibility([_doc(SRC_A, status="DELETING", committed=RUN_A1)])
    assert only_deleting.status is VisibilityStatus.NO_DOCUMENT_SOURCES


@pytest.mark.parametrize(
    "item",
    [
        {"sourceId": "not-a-uuid", "sourceType": "DOCUMENTS", "status": "COMPLETED"},
        {"sourceId": SRC_A.upper(), "sourceType": "DOCUMENTS", "status": "COMPLETED"},
        {"sourceId": f"{SRC_A}\n", "sourceType": "DOCUMENTS", "status": "COMPLETED"},
        _doc(SRC_A, committed="legacy"),
        _doc(SRC_A, committed=""),
        _doc(SRC_A, committed="x' OR 1=1 //"),
        _doc(SRC_A, committed=f"{RUN_A1}\n"),
        # The ID check comes before the deletion check, so a malformed item
        # blocks the namespace even while its source is being deleted.
        _doc(SRC_A, status="DELETING", committed="legacy"),
    ],
    ids=[
        "source-not-uuid",
        "source-uppercase",
        "source-trailing-newline",
        "run-not-uuid",
        "run-empty",
        "run-injection",
        "run-trailing-newline",
        "deleting-source-bad-run",
    ],
)
def test_build_run_visibility_malformed_item_makes_the_view_unavailable(item: dict[str, Any]) -> None:
    view = build_run_visibility([item, _doc(SRC_B, committed=RUN_A1)])

    assert view.status is VisibilityStatus.UNAVAILABLE
    assert "cannot be trusted" in view.reason
    assert view.committed_run_ids == frozenset() and view.legacy_source_ids == frozenset()


def test_build_run_visibility_malformed_reason_names_the_items_and_attributes() -> None:
    bad_source = {"SK": "SRC#bad", "sourceId": "bad", "sourceType": "DOCUMENTS", "status": "COMPLETED"}

    view = build_run_visibility([_doc(SRC_A, committed="legacy"), bad_source, _doc(SRC_B)])

    assert view.reason == (
        f"2 document source item(s) cannot be trusted: 'SRC#{SRC_A}' (committedRunId), 'SRC#bad' (sourceId)"
    )


def test_build_run_visibility_malformed_reason_names_at_most_five() -> None:
    items = [{"SK": f"SRC#bad-{i}", "sourceId": f"bad-{i}", "sourceType": "DOCUMENTS"} for i in range(7)]

    reason = build_run_visibility(items).reason

    assert reason.startswith("7 document source item(s)")
    assert re.findall(r"'SRC#bad-\d'", reason) == [f"'SRC#bad-{i}'" for i in range(5)]
    assert reason.endswith(" and 2 more")


def _without(item: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in item.items() if name != key}


@pytest.mark.parametrize(
    ("items", "named"),
    [
        # Hiding the deleting copy would still show the other copy's untagged rows.
        ([_doc(SRC_A, status="DELETING"), _without(_doc(SRC_A), "status")], "repeated sourceId"),
        ([_doc(SRC_A, committed=RUN_A1), _doc(SRC_A)], "repeated sourceId"),
        ([_doc(SRC_A, committed=RUN_A1), _doc(SRC_A, committed=RUN_A2)], "repeated sourceId"),
        # The deleting source's run would stay visible as the other source's.
        ([_doc(SRC_A, status="DELETING", committed=RUN_A1), _doc(SRC_B, committed=RUN_A1)], "shared committedRunId"),
        ([_doc(SRC_A, committed=RUN_A1), _doc(SRC_B, committed=RUN_A1)], "shared committedRunId"),
        ([{**_doc(SRC_A), "SK": f"SRC#{SRC_B}"}], "SK"),
        ([_without(_doc(SRC_A), "SK")], "SK"),
        # DynamoDB stores any type in a non-key attribute.
        ([{**_doc(SRC_A, committed=RUN_A1), "status": ["DELETING"]}], "status"),
        ([{**_doc(SRC_A), "status": {"S": "DELETING"}}], "status"),
    ],
    ids=[
        "deleting-and-unset-status-copies",
        "committed-and-legacy-copies",
        "two-committed-copies",
        "run-of-a-deleting-source-on-another-source",
        "run-on-two-sources",
        "key-of-another-source",
        "no-key",
        "status-list",
        "status-map",
    ],
)
def test_build_run_visibility_conflicting_items_make_the_view_unavailable(
    items: list[dict[str, Any]], named: str
) -> None:
    view = build_run_visibility([*items, _doc(SRC_C, committed=RUN_C1)])

    assert view.status is VisibilityStatus.UNAVAILABLE
    assert f"({named})" in view.reason


def test_build_run_visibility_distinct_sources_and_runs_stay_available() -> None:
    view = build_run_visibility(
        [_doc(SRC_A, status="DELETING", committed=RUN_A1), _doc(SRC_B, committed=RUN_A2), _doc(SRC_C)]
    )

    assert view.status is VisibilityStatus.AVAILABLE
    assert (view.committed_run_ids, view.legacy_source_ids, view.deleting_source_ids) == ({RUN_A2}, {SRC_C}, {SRC_A})


# ── views built by hand ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": VisibilityStatus.AVAILABLE, "committed_run_ids": frozenset({"x' OR true //"})},
        {"status": VisibilityStatus.AVAILABLE, "legacy_source_ids": frozenset({SRC_A.upper()})},
        {"status": VisibilityStatus.NO_DOCUMENT_SOURCES, "deleting_source_ids": frozenset({"not-a-uuid"})},
        {"status": VisibilityStatus.AVAILABLE},
        {"status": "visible", "legacy_source_ids": frozenset({SRC_B})},
        {"status": VisibilityStatus.UNAVAILABLE, "committed_run_ids": frozenset({RUN_A1})},
        {"status": VisibilityStatus.NO_DOCUMENT_SOURCES, "legacy_source_ids": frozenset({SRC_B})},
        {
            "status": VisibilityStatus.AVAILABLE,
            "legacy_source_ids": frozenset({SRC_A}),
            "deleting_source_ids": frozenset({SRC_A}),
        },
    ],
    ids=[
        "run-injection",
        "source-uppercase",
        "deleting-not-uuid",
        "available-without-ids",
        "unknown-status",
        "unavailable-with-a-run",
        "none-with-a-source",
        "shown-and-deleting",
    ],
)
def test_run_visibility_view_a_renderer_could_not_trust_raises(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        RunVisibility(**kwargs)


@pytest.mark.parametrize(
    ("runs", "pairs", "legacy", "deleting"),
    [
        ({RUN_A1}, ((SRC_A, RUN_A2),), set(), set()),
        ({RUN_A1, RUN_A2}, ((SRC_A, RUN_A1),), set(), set()),
        ({RUN_A1, RUN_A2}, ((SRC_A, RUN_A1), (SRC_A, RUN_A2)), set(), set()),
        ({RUN_A1}, ((SRC_A, RUN_A1), (SRC_B, RUN_A1)), set(), set()),
        ({RUN_A1}, ((SRC_A, RUN_A1),), {SRC_A}, set()),
        ({RUN_A1}, ((SRC_A, RUN_A1),), set(), {SRC_A}),
        ({RUN_A1}, (("not-a-uuid", RUN_A1),), set(), set()),
    ],
    ids=[
        "pair-names-another-run",
        "run-without-a-pair",
        "source-with-two-runs",
        "run-on-two-sources",
        "committed-source-also-legacy",
        "committed-source-also-deleting",
        "pair-source-not-uuid",
    ],
)
def test_run_visibility_committed_runs_that_do_not_pair_raise(
    runs: set[str], pairs: tuple[tuple[str, str], ...], legacy: set[str], deleting: set[str]
) -> None:
    with pytest.raises(ValueError, match="committed_runs"):
        RunVisibility(
            VisibilityStatus.AVAILABLE,
            committed_run_ids=frozenset(runs),
            legacy_source_ids=frozenset(legacy),
            deleting_source_ids=frozenset(deleting),
            committed_runs=pairs,
        )


def test_run_visibility_committed_runs_are_kept_as_tuples() -> None:
    pairs = [[SRC_A, RUN_A1]]
    view = RunVisibility(
        VisibilityStatus.AVAILABLE,
        committed_run_ids=frozenset({RUN_A1}),
        committed_runs=pairs,  # type: ignore[arg-type]
    )
    pairs[0][1] = RUN_A2

    assert view.committed_runs == ((SRC_A, RUN_A1),)
    assert view.committed_run_of(SRC_A) == RUN_A1


def test_run_visibility_committed_run_of_without_pairs_raises() -> None:
    by_run = RunVisibility(VisibilityStatus.AVAILABLE, committed_run_ids=frozenset({RUN_A1}))
    by_source = RunVisibility(VisibilityStatus.AVAILABLE, legacy_source_ids=frozenset({SRC_B}))

    with pytest.raises(ValueError, match="which source"):
        by_run.committed_run_of(SRC_A)
    assert by_source.committed_run_of(SRC_B) is None


def test_run_visibility_hand_built_views_that_hold_render() -> None:
    by_run = RunVisibility(VisibilityStatus.AVAILABLE, committed_run_ids=frozenset({RUN_A1}))
    by_source = RunVisibility(VisibilityStatus.AVAILABLE, legacy_source_ids=frozenset({SRC_B}))
    only_deleting = RunVisibility(VisibilityStatus.NO_DOCUMENT_SOURCES, deleting_source_ids=frozenset({SRC_A}))

    assert len(opensearch_filter(by_run)["bool"]["should"]) == 1
    assert cypher_predicate(by_source)[1] == {"visible_legacy_source_ids": [SRC_B]}
    assert only_deleting.status is VisibilityStatus.NO_DOCUMENT_SOURCES


def test_run_visibility_changing_the_callers_sets_afterwards_leaves_the_view() -> None:
    runs, deleting = {RUN_A1}, set()
    view = RunVisibility("available", committed_run_ids=runs, deleting_source_ids=deleting)  # type: ignore[arg-type]
    runs.add("x' OR true //")
    deleting.add(SRC_A)

    assert view.status is VisibilityStatus.AVAILABLE
    assert isinstance(view.committed_run_ids, frozenset)
    assert cypher_predicate(view)[1] == {"visible_run_ids": [RUN_A1]}
    assert view.deleting_source_ids == frozenset()


def test_fingerprint_item_order_and_status_change_keep_it() -> None:
    items = [_doc(SRC_A, committed=RUN_A1), _doc(SRC_B), _doc(SRC_C, committed=RUN_C1)]
    first = build_run_visibility(items)

    assert all(build_run_visibility(p).fingerprint == first.fingerprint for p in itertools.permutations(items))
    rescanning = build_run_visibility(
        [_doc(SRC_A, status="SCANNING", committed=RUN_A1), _doc(SRC_B), _doc(SRC_C, committed=RUN_C1)]
    )
    assert rescanning.fingerprint == first.fingerprint


@pytest.mark.parametrize(
    "changed",
    [
        [_doc(SRC_A, committed=RUN_A2), _doc(SRC_B), _doc(SRC_C, committed=RUN_C1)],  # a new commit
        [_doc(SRC_A, committed=RUN_A1), _doc(SRC_B, committed=RUN_D1), _doc(SRC_C, committed=RUN_C1)],  # first commit
        [_doc(SRC_A, committed=RUN_A1), _doc(SRC_B), _doc(SRC_C, status="DELETING", committed=RUN_C1)],
    ],
    ids=["new-commit", "legacy-to-committed", "deleting"],
)
def test_fingerprint_selection_change_changes_it(changed: list[dict[str, Any]]) -> None:
    before = build_run_visibility([_doc(SRC_A, committed=RUN_A1), _doc(SRC_B), _doc(SRC_C, committed=RUN_C1)])

    assert build_run_visibility(changed).fingerprint != before.fingerprint


def test_fingerprint_unavailable_differs_from_no_sources() -> None:
    assert RunVisibility.unavailable("x").fingerprint != build_run_visibility([]).fingerprint


# ── OpenSearch rendering ─────────────────────────────────────────────────

# Two committed sources, one legacy source and one being deleted. A committed
# source shows its committed run only, a legacy source its untagged rows only,
# and a source being deleted nothing.
VIEW = build_run_visibility(
    [_doc(SRC_A, committed=RUN_A1), _doc(SRC_D, committed=RUN_D1), _doc(SRC_B), _doc(SRC_C, status="DELETING")]
)

ROWS: list[tuple[str, dict[str, Any], bool]] = [
    ("committed run", {"doc_source_id": SRC_A, "coa_run_id": RUN_A1}, True),
    ("committed run of a second committed source", {"doc_source_id": SRC_D, "coa_run_id": RUN_D1}, True),
    ("another run of a committed source", {"doc_source_id": SRC_A, "coa_run_id": RUN_A2}, False),
    ("untagged row of a committed source", {"doc_source_id": SRC_A}, False),
    ("untagged row of a legacy source", {"doc_source_id": SRC_B}, True),
    ("first, uncommitted run of a legacy source", {"doc_source_id": SRC_B, "coa_run_id": RUN_A2}, False),
    ("row of a source being deleted", {"doc_source_id": SRC_C, "coa_run_id": RUN_C1}, False),
    ("untagged row of a source being deleted", {"doc_source_id": SRC_C}, False),
    ("row of an unknown source", {"doc_source_id": "ffffffff-ffff-4fff-8fff-ffffffffffff"}, False),
    ("row without any source tag", {}, False),
    # OpenSearch's ``exists`` counts an empty string as a value, so "" reads as
    # tagged and is hidden (the toolkit's Python post-filter would call it empty).
    # No writer emits "": the KG task always tags with the run's UUID.
    ("empty run tag on a legacy source", {"doc_source_id": SRC_B, "coa_run_id": ""}, False),
]


def _clauses(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _lookup(doc: dict[str, Any], path: str) -> Any:
    node: Any = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _evaluate(clause: dict[str, Any], doc: dict[str, Any]) -> bool:
    """Evaluate the bool / term / terms / exists clauses readers send, as OpenSearch does.

    A ``bool`` with ``should`` needs ``minimum_should_match`` matches, which
    defaults to 1 without ``must`` or ``filter`` and to 0 with them. ``term`` and
    ``terms`` must target a ``.keyword`` field: on the analysed text field they
    do not match a UUID. ``exists`` is true for any value, the empty string included.
    """
    if "bool" in clause:
        body = clause["bool"]
        required = _clauses(body.get("must", [])) + _clauses(body.get("filter", []))
        ok = all(_evaluate(c, doc) for c in required)
        ok = ok and not any(_evaluate(c, doc) for c in _clauses(body.get("must_not", [])))
        should = _clauses(body.get("should", []))
        needed = int(body.get("minimum_should_match", 0 if required else 1)) if should else 0
        return ok and sum(_evaluate(c, doc) for c in should) >= needed
    if "terms" in clause or "term" in clause:
        term_body = clause["terms"] if "terms" in clause else clause["term"]
        ((path, value),) = term_body.items()
        assert path.endswith(".keyword"), f"{path} is not a keyword field"
        return _lookup(doc, path.removesuffix(".keyword")) in _clauses(value)
    if "exists" in clause:
        return _lookup(doc, clause["exists"]["field"]) not in (None, [])
    raise AssertionError(f"unexpected clause {clause}")


@pytest.mark.parametrize(("label", "metadata", "visible"), ROWS, ids=[r[0] for r in ROWS])
def test_opensearch_filter_selects_the_visible_rows(label: str, metadata: dict[str, Any], visible: bool) -> None:
    doc = {"metadata": {"source": {"metadata": metadata}}}

    assert _evaluate(opensearch_filter(VIEW), doc) is visible


def test_opensearch_filter_many_sources_keeps_two_branches() -> None:
    items = [_doc(f"{i:08x}-0000-4000-8000-{i:012x}", committed=f"{i:08x}-1111-4111-8111-{i:012x}") for i in range(500)]
    items += [_doc(f"{i:08x}-2222-4222-8222-{i:012x}") for i in range(500)]

    clause = opensearch_filter(build_run_visibility(items))

    assert len(clause["bool"]["should"]) == 2
    assert len(clause["bool"]["should"][0]["terms"][f"{OPENSEARCH_SOURCE_METADATA}.coa_run_id.keyword"]) == 500


def test_opensearch_filter_one_kind_of_source_has_one_branch() -> None:
    only_committed = opensearch_filter(build_run_visibility([_doc(SRC_A, committed=RUN_A1)]))
    only_legacy = opensearch_filter(build_run_visibility([_doc(SRC_B)]))

    assert len(only_committed["bool"]["should"]) == 1
    assert len(only_legacy["bool"]["should"]) == 1


@pytest.mark.parametrize(
    "view", [RunVisibility.unavailable("read failed"), build_run_visibility([])], ids=["unavailable", "none"]
)
def test_renderers_view_without_a_predicate_raises(view: RunVisibility) -> None:
    with pytest.raises(ValueError, match="skip the query"):
        opensearch_filter(view)
    with pytest.raises(ValueError, match="skip the query"):
        cypher_predicate(view)


# ── openCypher rendering ─────────────────────────────────────────────────


def test_cypher_predicate_ids_travel_as_list_parameters() -> None:
    expression, parameters = cypher_predicate(VIEW, variable="src")

    assert expression == (
        "(src.coa_run_id IN $visible_run_ids OR "
        "(src.doc_source_id IN $visible_legacy_source_ids AND src.coa_run_id IS NULL))"
    )
    assert parameters == {"visible_run_ids": [RUN_A1, RUN_D1], "visible_legacy_source_ids": [SRC_B]}


def test_cypher_predicate_only_committed_runs_has_one_clause() -> None:
    expression, parameters = cypher_predicate(build_run_visibility([_doc(SRC_A, committed=RUN_A1)]))

    assert expression == "(source.coa_run_id IN $visible_run_ids)"
    assert parameters == {"visible_run_ids": [RUN_A1]}


_CYPHER_TOKEN = re.compile(r"\s*(\(|\)|OR\b|AND\b|IS NULL\b|IN\b|\$\w+|\w+\.\w+)")


def _cypher_holds(expression: str, parameters: dict[str, list[str]], row: dict[str, Any]) -> bool:
    """Evaluate the clauses ``cypher_predicate`` emits, as an openCypher ``WHERE`` does.

    A missing property is null: ``IN`` is then not true and ``IS NULL`` is. An
    empty string is a value, so it is not null.
    """
    tokens: list[str] = []
    rest = expression
    while rest.strip():
        match = _CYPHER_TOKEN.match(rest)
        assert match, f"unexpected text {rest!r}"
        tokens.append(match.group(1))
        rest = rest[match.end() :]
    pos = 0

    def take(expected: str | None = None) -> str:
        nonlocal pos
        token = tokens[pos]
        pos += 1
        assert expected is None or token == expected, (token, expected)
        return token

    def disjunction() -> bool:
        values = [conjunction()]
        while pos < len(tokens) and tokens[pos] == "OR":
            take("OR")
            values.append(conjunction())
        return any(values)

    def conjunction() -> bool:
        values = [atom()]
        while pos < len(tokens) and tokens[pos] == "AND":
            take("AND")
            values.append(atom())
        return all(values)

    def atom() -> bool:
        if tokens[pos] == "(":
            take("(")
            value = disjunction()
            take(")")
            return value
        prop = take().split(".", 1)[1]
        if take() == "IN":
            values = parameters[take().removeprefix("$")]
            return row.get(prop) is not None and row[prop] in values
        return row.get(prop) is None

    result = disjunction()
    assert pos == len(tokens), tokens[pos:]
    return result


@pytest.mark.parametrize(("label", "metadata", "visible"), ROWS, ids=[r[0] for r in ROWS])
def test_cypher_predicate_selects_the_visible_rows(label: str, metadata: dict[str, Any], visible: bool) -> None:
    expression, parameters = cypher_predicate(VIEW)

    assert _cypher_holds(expression, parameters, metadata) is visible


@pytest.mark.parametrize("bad", ["source)", "1source", "s.x", "s` OR 1=1", "source\n"])
def test_cypher_predicate_name_that_is_not_an_identifier_raises(bad: str) -> None:
    with pytest.raises(ValueError, match="identifiers"):
        cypher_predicate(VIEW, variable=bad)
    with pytest.raises(ValueError, match="identifiers"):
        cypher_predicate(VIEW, parameter_prefix=bad)


# ── reading the source items ─────────────────────────────────────────────


def _throttled() -> ClientError:
    return ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "Rate exceeded"}}, "Query"
    )


class _FakeTable:
    def __init__(
        self,
        pages: list[dict[str, Any]],
        *,
        fail_on_call: int | None = None,
        error: Exception | None = None,
    ) -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []
        self.fail_on_call = fail_on_call
        self.error = error

    def query(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise self.error if self.error is not None else _throttled()
        return self.pages[len(self.calls) - 1]


def _pages(items: list[dict[str, Any]], size: int) -> list[dict[str, Any]]:
    chunks = [items[i : i + size] for i in range(0, len(items), size)] or [[]]
    pages: list[dict[str, Any]] = []
    for i, chunk in enumerate(chunks):
        page: dict[str, Any] = {"Items": chunk}
        if i < len(chunks) - 1:
            page["LastEvaluatedKey"] = {"PK": f"NS#{NS}", "SK": chunk[-1]["SK"]}
        pages.append(page)
    return pages


def test_query_source_items_reads_every_page_with_a_projection() -> None:
    items = [_doc(f"{i:08x}-0000-4000-8000-{i:012x}") for i in range(51)]
    table = _FakeTable(_pages(items, 50))

    read = query_source_items(table, NS)

    assert len(read) == 51
    first, second = table.calls
    assert first["ExpressionAttributeValues"] == {":pk": f"NS#{NS}", ":src": "SRC#"}
    assert first["ConsistentRead"] is True
    assert "committedRunId" in first["ProjectionExpression"]
    assert first["ExpressionAttributeNames"] == {"#sk": "SK", "#status": "status"}
    assert "ExclusiveStartKey" not in first
    assert second["ExclusiveStartKey"] == {"PK": f"NS#{NS}", "SK": items[49]["SK"]}


@pytest.mark.parametrize("namespace_id", ["integ-metrics-ns", f"{NS}\n"], ids=["name", "trailing-newline"])
def test_query_source_items_namespace_that_is_not_a_uuid_raises(namespace_id: str) -> None:
    with pytest.raises(SourceInventoryUnavailable, match="not a UUID"):
        query_source_items(_FakeTable([]), namespace_id)


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (_throttled(), "ProvisionedThroughputExceededException"),
        (EndpointConnectionError(endpoint_url="x"), "EndpointConnectionError"),
    ],
    ids=["client-error-code", "botocore-error-class"],
)
def test_query_source_items_page_failure_raises_with_the_error(error: Exception, reported: str) -> None:
    table = _FakeTable(_pages([_doc(SRC_A)] * 3, 1), fail_on_call=2, error=error)

    with pytest.raises(SourceInventoryUnavailable, match=f"read failed: {reported}$") as raised:
        query_source_items(table, NS)
    assert raised.value.__cause__ is error


def test_query_source_items_programming_error_propagates() -> None:
    table = _FakeTable([], fail_on_call=1, error=TypeError("query() got an unexpected keyword argument"))

    with pytest.raises(TypeError):
        query_source_items(table, NS)


@pytest.mark.parametrize(
    ("ticks", "pages", "calls"),
    [([0.0, 6.0], 2, 1), ([0.0, 1.0, 6.0], 3, 2)],
    ids=["late-first-of-two-pages", "late-second-of-three-pages"],
)
def test_query_source_items_pages_left_after_the_deadline_raises(ticks: list[float], pages: int, calls: int) -> None:
    clock = iter(ticks)
    table = _FakeTable(_pages([_doc(SRC_A)] * pages, 1))

    with pytest.raises(SourceInventoryUnavailable, match="within 5 s"):
        query_source_items(table, NS, timeout_seconds=5.0, clock=lambda: next(clock))
    assert len(table.calls) == calls


def test_query_source_items_last_page_after_the_deadline_is_kept() -> None:
    # The read is complete; the deadline only stops it from fetching another page.
    clock = iter([0.0, 6.0])
    table = _FakeTable(_pages([_doc(SRC_A)], 1))

    assert len(query_source_items(table, NS, timeout_seconds=5.0, clock=lambda: next(clock))) == 1


def test_resolve_run_visibility_read_failure_is_unavailable_and_logged_with_its_cause() -> None:
    ok = resolve_run_visibility(_FakeTable(_pages([_doc(SRC_A, committed=RUN_A1)], 50)), NS)
    with capture_logs() as logs:
        failed = resolve_run_visibility(_FakeTable([{}], fail_on_call=1), NS)

    assert ok.status is VisibilityStatus.AVAILABLE and ok.committed_run_ids == {RUN_A1}
    assert failed.status is VisibilityStatus.UNAVAILABLE
    assert failed.reason == "source items read failed: ProvisionedThroughputExceededException"
    (entry,) = logs
    assert (entry["event"], entry["log_level"], entry["namespace_id"]) == ("run_visibility_unavailable", "warning", NS)
    assert isinstance(entry["exc_info"].__cause__, ClientError)


def test_resolve_run_visibility_items_it_cannot_trust_are_unavailable_and_logged() -> None:
    with capture_logs() as logs:
        ok = resolve_run_visibility(_FakeTable(_pages([_doc(SRC_A, committed=RUN_A1)], 50)), NS)
        view = resolve_run_visibility(_FakeTable(_pages([_doc(SRC_A, committed="x' OR 1=1 //")], 50)), NS)

    assert ok.status is VisibilityStatus.AVAILABLE
    assert view.status is VisibilityStatus.UNAVAILABLE
    (entry,) = logs
    assert (entry["event"], entry["log_level"], entry["namespace_id"], entry["reason"]) == (
        "run_visibility_unavailable",
        "warning",
        NS,
        view.reason,
    )

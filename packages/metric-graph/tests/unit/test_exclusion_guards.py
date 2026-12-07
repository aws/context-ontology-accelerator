# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Exclusion guards, the shared flag, polarity with the flag off, and every operator.

The cohort exclusion guard must refuse a NOT EXISTS body that shares any variable but ?member with the included
pattern. Other exclusion tampers include MINUS, OPTIONAL with
!BOUND, FILTER (!EXISTS ...), dropping the included part and a UNION. COA_ALLOW_EXCLUSION is off for off, false, 0
and no, stripped and case-insensitive. With the flag off a polarity member refuses unsupported_feature, as on SQL.
The declared comparison holds at the boundary for <, <= and =, and absence under exclusion.
Fixture: buyers = C1, C2, C3; jazz = C1, C2; soccer = C1; jazz scores C1 0.9 and 0.6, C2 0.8.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from cohort_support import cohort
from measure_support import AFFINITY, CUSTOMER, ID, JAZZ, RDF_TYPE, SCORE, TARGET, interest, write_fixture

from coa_metric_graph import measure_cohort
from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
NOT_SOCCER = {**interest(ID + "soccer"), "polarity": "exclude"}
COUNT = {"metrics": ["member_count"]}
MEMBERS = {"read": "members", "maxMembers": 10}
GUARDED = ("refused", "guard", "unsupported_query")
UNSERVED = ("refused", "request_shape", "unsupported_feature")


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result.get("value")


def negated(transform: Callable[[str], str]) -> Callable[[str], str]:
    """Apply a tamper to the FILTER NOT EXISTS line only."""

    def tamper(query: str) -> str:
        lines = query.split("\n")
        return "\n".join(transform(line) if "FILTER NOT EXISTS" in line else line for line in lines)

    return tamper


def dropped_included(query: str) -> str:
    return re.sub(r"    \{\n(?:      [^\n]*\n)+    \}\n", "", query, count=1)


UNION = "    }\n    UNION\n    {\n    }\n    FILTER"
TAMPERS: dict[str, tuple[list[dict[str, object]], dict[str, object], Callable[[str], str]]] = {
    "T1_count": ([BUYERS, NOT_SOCCER], COUNT, negated(lambda line: line.replace("?c1_v0", "?c0_v1"))),
    "T1b_members": ([BUYERS, NOT_SOCCER], MEMBERS, negated(lambda line: line.replace("?c1_v0", "?c0_v1"))),
    "T2_interest": ([interest(), NOT_SOCCER], COUNT, negated(lambda line: line.replace("?c1_v0", "?c0_v0"))),
    "minus": ([BUYERS, NOT_SOCCER], COUNT, negated(lambda line: line.replace("FILTER NOT EXISTS", "MINUS"))),
    "not_exists_operator": ([BUYERS, NOT_SOCCER], COUNT,
                            negated(lambda line: line.replace("FILTER NOT EXISTS {", "FILTER (!EXISTS {") + ")")),
    "optional_unbound": ([BUYERS, NOT_SOCCER], COUNT, negated(
        lambda line: line.replace("FILTER NOT EXISTS {", "OPTIONAL {").replace("?member", "?other", 1)
        + " FILTER (!BOUND(?other))")),
    "dropped_included": ([BUYERS, NOT_SOCCER], COUNT, dropped_included),
    "union": ([BUYERS, NOT_SOCCER], COUNT, lambda q: q.replace("    }\n    FILTER", UNION, 1)),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_an_exclusion_tamper_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    segments, read, tamper = TAMPERS[name]
    render = measure_cohort.render_cohort

    def tampered(*args: object, **kwargs: object) -> str:
        query = render(*args, **kwargs)  # type: ignore[arg-type]
        changed = tamper(query)
        assert changed != query, name
        return changed

    monkeypatch.setattr(measure_cohort, "render_cohort", tampered)
    result = cohort(write_fixture(tmp_path), {"segments": segments, **read})  # the cohort route
    assert outcome(result)[:2] == GUARDED[:2], (name, outcome(result))  # type: ignore[index]


@pytest.mark.parametrize("flag", ["no", "No", " off", "off\n", "FALSE", " 0 "])
def test_every_off_spelling_turns_exclusion_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", flag)
    result = execute_measure(*write_fixture(tmp_path), {"segments": [BUYERS, NOT_SOCCER], **COUNT})
    assert outcome(result) == UNSERVED


@pytest.mark.parametrize("flag", ["on", "yes", "1", "true"])
def test_other_values_keep_exclusion_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", flag)
    assert outcome(execute_measure(*write_fixture(tmp_path), {"segments": [BUYERS, NOT_SOCCER], **COUNT})) == 2


@pytest.mark.parametrize("read", [COUNT, MEMBERS, {"metrics": ["sum_amount"]}])
def test_an_excluded_member_refuses_while_the_flag_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict[str, object]
) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", "off")  # an included one is answered (as tier1)
    request = {"segments": [BUYERS, NOT_SOCCER], **read}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == UNSERVED


def scored(name: str, op: str) -> dict[str, object]:
    decimal = {"kind": "literal", "datatype": "http://www.w3.org/2001/XMLSchema#decimal"}
    return {"queryBackend": "SPARQL", "dataSourceId": "fm", "memberKey": "?member", "name": f"jazz_{name}",
            "body": f"?member <{AFFINITY}> ?h .\n?h <{TARGET}> ?topic .\n?h <{SCORE}> ?s .\nFILTER (?s {op} ?level)",
            "parameters": {"topic": {"type": "entity", "binding": {"kind": "iri"}},
                           "level": {"type": "number", "minimum": 0, "maximum": 1, "binding": decimal}}}  # fmt: skip


OPERATORS = {"lt": "<", "le": "<=", "eq": "="}
DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
EXTRA = (
    f'<{ID}C3> <{AFFINITY}> <{ID}i5> . <{ID}i5> <{TARGET}> <{JAZZ}> ; <{SCORE}> "0"^^<{DECIMAL}> .\n'
    f"<{ID}C4> <{AFFINITY}> <{ID}i6> . <{ID}i6> <{TARGET}> <{JAZZ}> .\n"
    f"<{ID}C4> <{RDF_TYPE}> <{CUSTOMER}> .\n"
)  # C3 jazz 0, C4 a jazz affinity with no score; C4 is a member of the fixture's class


def members(tmp_path: Path, segments: list[dict[str, object]], name: str) -> object:
    # one scored segment, last: measure_support finds predicates with a <...> regex over the joined bodies
    paths = write_fixture(tmp_path, extra_segments=(scored(name, OPERATORS[name]),))
    trig = tmp_path / "fm.trig"
    trig.write_text(trig.read_text().replace("\n}\n", "\n" + EXTRA + "}\n"))
    return outcome(execute_measure(*paths, {"segments": segments, **MEMBERS}))


@pytest.mark.parametrize(
    ("op", "bound", "expected"),
    [
        ("<", 0.8, ["C1", "C3"]),  # C1's 0.6, C3's 0; C2's 0.8 is not < 0.8
        ("<", 0, []),
        ("<=", 0.8, ["C1", "C2", "C3"]),
        ("<=", 0, ["C3"]),
        ("=", 0.8, ["C2"]),
        ("=", 0.80001, []),
        ("=", 0, ["C3"]),  # a stored 0, never an absent score (C4)
    ],
)
def test_every_declared_operator_holds_at_its_boundary(
    tmp_path: Path, op: str, bound: float, expected: list[str]
) -> None:
    name = next(key for key, value in OPERATORS.items() if value == op)
    segment = {"segment": f"jazz_{name}", "params": {"topic": JAZZ, "level": bound}}
    assert members(tmp_path, [segment], name) == expected


def test_absence_under_exclusion(tmp_path: Path) -> None:
    excluded = {"segment": "jazz_le", "params": {"topic": JAZZ, "level": 1}, "polarity": "exclude"}  # every scored one
    assert members(tmp_path, [interest(), excluded], "le") == ["C4"]  # C4's affinity has no score edge

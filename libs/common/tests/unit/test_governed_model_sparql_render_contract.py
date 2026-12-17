# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SPARQL render contract, so the console's definition view renders what serve runs.

tests/unit/fixtures/sparql-body-render.json holds stored bodies and the text coa_common's render_sparql
gives for them: ``named_cases`` (every operator and every construct render_sparql emits) and ``fuzz_cases``
('s parity fuzz, seed 7, 300 bodies decode_body admits). This module pins the fixture
to render_sparql; packages/web-app/src/pages/graph-metric-definition.test.ts pins the console's renderer to
it. Regenerate from libs/common: PYTHONPATH=src python tests/unit/test_governed_model_sparql_render_contract.py
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import Any

import pytest
from coa_common.governed_model.bodies import decode_body
from coa_common.governed_model.sparql_text import render_sparql
from coa_common.testing import dumps_records

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).resolve().parents[4] / "tests" / "unit" / "fixtures" / "sparql-body-render.json"
_COMMENT = (
    "Stored SPARQL bodies and render_sparql's text; generated and pinned by "
    "libs/common/tests/unit/test_governed_model_sparql_render_contract.py, rendered by the console's "
    "graph-metric-definition.test.ts."
)
S = "https://example.test/affinity/schema/"
XSD = "http://www.w3.org/2001/XMLSchema#"
OPS = ("EQ", "NE", "GT", "LT", "GTE", "LTE")
LITERALS = ["plain", 'a "quoted" one', "back\\slash", "line\nbreak", "tab\there", "ünïcödé 日本", "\U0001f600 emoji",
            "#hash", "<angle>", "it's", "", "  spaced  "]  # fmt: skip


def _body(pattern: list[dict[str, Any]], filters: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    sparql: dict[str, Any] = {"languageVersion": "1.1", "memberVariable": "member", "pattern": pattern}
    if filters:
        sparql["filters"] = filters
    return {"sparql": sparql}


def _case(name: str, body: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "body": body, "text": render_sparql(decode_body(body))}


def named_cases() -> list[dict[str, Any]]:
    """One case per construct: each term kind in each place, each literal form, each filter operator and value."""
    score = {"s": {"var": "a"}, "p": f"{S}score", "o": {"var": "score"}}
    member = {"s": {"var": "member"}, "p": f"{S}appAffinity", "o": {"var": "a"}}
    cases = [
        _case("var subject and object", _body([member])),
        _case("param object", _body([member, {"s": {"var": "a"}, "p": f"{S}target", "o": {"param": "app"}}])),
        _case("iri subject and object", _body([member, {"s": {"iri": f"{S}x"}, "p": f"{S}y", "o": {"iri": f"{S}z"}}])),
        _case("plain literal", _body([{"s": {"var": "member"}, "p": f"{S}dma", "o": {"literal": "Metro West"}}])),
        _case("empty literal", _body([{"s": {"var": "member"}, "p": f"{S}dma", "o": {"literal": ""}}])),
        _case(
            "escaped literal (quote, backslash, newline, tab)",
            _body([{"s": {"var": "member"}, "p": f"{S}note", "o": {"literal": 'a "b" \\c\nd\te'}}]),
        ),
        _case(
            "non-ASCII literal",
            _body([{"s": {"var": "member"}, "p": f"{S}dma", "o": {"literal": "Métro 日本 \U0001f600"}}]),
        ),
        _case(
            "language-tagged literal",
            _body(
                [{"s": {"var": "member"}, "p": f"{S}dma", "o": {"literal": "Metro", "datatype": "urn:coa:lang:en-us"}}]
            ),
        ),
        _case(
            "typed literal",
            _body([{"s": {"var": "member"}, "p": f"{S}since", "o": {"literal": "2024", "datatype": f"{XSD}integer"}}]),
        ),
    ]
    for op in OPS:
        cases.append(
            _case(
                f"filter {op} on a parameter",
                _body([member, score], [{"var": "score", "op": op, "value": {"param": "floor"}}]),
            )
        )
        literal = {"literal": "0.5", "datatype": f"{XSD}decimal"}
        cases.append(
            _case(
                f"filter {op} on a typed literal",
                _body([member, score], [{"var": "score", "op": op, "value": literal}]),
            )
        )
    cases.append(
        _case(
            "two filters",
            _body(
                [member, score],
                [
                    {"var": "score", "op": "GT", "value": {"param": "floor"}},
                    {"var": "score", "op": "NE", "value": {"literal": "1"}},
                ],
            ),
        )
    )
    return cases


def _term(rng: random.Random, kind: str) -> dict[str, Any]:
    if kind == "var":
        return {"var": rng.choice(["member", "a", "x1", "score"])}
    if kind == "param":
        return {"param": rng.choice(["app", "floor", "genre"])}
    if kind == "iri":
        return {"iri": rng.choice(["https://example.test/id/app/youstream", "https://ex.test/a#b", "urn:x:y"])}
    term: dict[str, Any] = {"literal": rng.choice(LITERALS)}
    draw = rng.random()
    if draw < 0.3:
        term["datatype"] = "urn:coa:lang:" + rng.choice(["en", "en-us", "de"])
    elif draw < 0.6:
        term["datatype"] = XSD + rng.choice(["integer", "decimal", "string", "date"])
    return term


def fuzz_cases(seed: int = 7, count: int = 300) -> list[dict[str, Any]]:
    """The parity fuzz: random bodies that decode_body admits, with render_sparql's text."""
    rng, out = random.Random(seed), []
    for tries in range(20000):
        if len(out) == count:
            break
        first = _term(rng, rng.choice(["var", "iri", "lit", "param"]))
        pattern = [{"s": {"var": "member"}, "p": "https://example.test/s/p0", "o": first}]
        for i in range(rng.randint(0, 3)):
            pattern.append({"s": _term(rng, rng.choice(["var", "iri"])), "p": f"https://example.test/s/p{i + 1}",
                            "o": _term(rng, rng.choice(["var", "iri", "lit", "param"]))})  # fmt: skip
        filters = [
            {"var": "score", "op": rng.choice(OPS), "value": _term(rng, rng.choice(["lit", "param"]))}
            for _ in range(rng.randint(0, 2))
        ]
        body = _body(pattern, filters)
        try:
            out.append(_case(f"fuzz {tries}", body))
        except Exception:  # noqa: BLE001  (a body decode_body refuses is not a case)
            continue
    return out


def fixture() -> dict[str, Any]:
    return {"_comment": _COMMENT, "cases": named_cases() + fuzz_cases()}


def test_the_committed_fixture_is_what_render_sparql_gives_today() -> None:
    assert fixture() == json.loads(FIXTURE.read_text())


def test_the_fixture_covers_every_operator_and_the_fuzz() -> None:
    names = [c["name"] for c in json.loads(FIXTURE.read_text())["cases"]]
    assert {f"filter {op} on a parameter" for op in OPS} <= set(names)
    assert {f"filter {op} on a typed literal" for op in OPS} <= set(names)
    assert sum(name.startswith("fuzz ") for name in names) == 300


if __name__ == "__main__":
    FIXTURE.write_text(dumps_records(fixture(), ensure_ascii=False))
    print(f"wrote {len(fixture()['cases'])} cases to {FIXTURE}", file=sys.stderr)

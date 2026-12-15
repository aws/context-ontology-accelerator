# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An empty Tier-2 answer says when a name it asks about is not in the data, instead of a bare 0."""

from __future__ import annotations

import pytest
from coa_serve.response_assembler import ResponseAssembler
from coa_serve.tier2.sparql.name_lookup import empty_answer
from coa_serve.tier2.sparql.stored_labels import LabelMatch, LabelUse, NameFinding
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

_APP = "http://example.org/ontology#appLabel"
_MISSING = {"name": "Hulu Live", "found": False, "matched": False, "stored": ["Hulu"], "property": _APP, "iris": []}
_MATCHED = {"name": "Peacok", "found": True, "matched": True, "stored": ["Peacock"], "property": _APP, "iris": ["x"]}
_UNMATCHED = {"name": "abc", "found": True, "matched": False, "stored": ["ABC (TV)"], "property": _APP, "iris": []}
_COUNT = "SELECT (COUNT(?h) AS ?n) WHERE { ?h <p> ?a }"


def _assemble(rows, findings, *, empty=True, debug=False):
    return ResponseAssembler().assemble_tier2(
        rows=rows, columns=list(rows[0]) if rows else [], sql_used=None, sparql="SELECT ...", confidence=0.9,
        ontology_version=None, data_sources=None, trace=TraceCollector(), namespace="ns", name_findings=findings,
        empty_answer=empty, include_sparql=debug,
    )  # fmt: skip


class TestTheAnswer:
    @pytest.mark.parametrize("rows", [[], [{"n": "0"}]])
    def test_an_empty_answer_names_what_is_not_stored(self, rows) -> None:
        result = _assemble(rows, [_MISSING])
        assert result.synthesized_answer.startswith("No stored name matches `Hulu Live` (closest: `Hulu`).")
        assert "this is not a count of 0" in result.synthesized_answer

    def test_the_penalty_is_applied_once(self) -> None:
        empty_rows, zero_count = _assemble([], [_MISSING]), _assemble([{"n": "0"}], [_MISSING])
        assert empty_rows.confidence.score == pytest.approx(zero_count.confidence.score)
        assert empty_rows.confidence.score == pytest.approx(_assemble([], []).confidence.score)

    def test_a_stored_name_the_test_misses_is_named(self) -> None:
        assert "`abc` is stored as `ABC (TV)`, which the query's test does not match" in (
            _assemble([], [_UNMATCHED]).synthesized_answer
        )

    def test_with_another_name_found_the_cause_is_not_asserted(self) -> None:
        text = _assemble([], [_MISSING, _MATCHED]).synthesized_answer
        assert "may be why" in text and "not a count of 0" not in text

    def test_a_zero_for_a_matched_name_is_an_answer(self) -> None:
        assert _assemble([{"n": "0"}], [_MATCHED]).synthesized_answer is None

    def test_a_non_empty_answer_is_left_alone(self) -> None:
        assert _assemble([{"n": "12"}], [_MISSING], empty=False).synthesized_answer is None

    def test_stored_names_never_render_as_markup(self) -> None:
        evil = {**_MISSING, "stored": ["![x](http://evil/x.png) [click](http://evil) `code`"]}
        text = _assemble([], [evil]).synthesized_answer
        assert "`![x](http://evil/x.png) [click](http://evil) 'code'`" in text

    def test_schema_terms_only_with_debug_detail(self) -> None:
        assert "property" not in _assemble([], [_MISSING]).metadata["names"][0]
        assert _assemble([], [_MISSING], debug=True).metadata["names"][0]["property"] == _APP


class TestEmptiness:
    @pytest.mark.parametrize(
        ("sparql", "rows", "empty"),
        [
            (_COUNT, [], True),
            (_COUNT, [{"n": "0"}], True),
            (_COUNT, [{"n": "3"}], False),
            ("SELECT ?code WHERE { ?x <p> ?code }", [{"code": "0"}], False),  # a "0" value is an answer
            ("SELECT ?g (COUNT(?h) AS ?n) WHERE { ?h <p> ?g } GROUP BY ?g", [{"g": "0", "n": "0"}], False),
            ("SELECT (AVG(?s) AS ?a) WHERE { ?h <p> ?s }", [{"a": "0.0"}], True),
        ],
    )
    def test_read_off_the_query(self, sparql, rows, empty) -> None:
        assert empty_answer(sparql, rows) is empty


class TestFindings:
    _USE = LabelUse(_APP, "Coke", "equals")

    def test_a_name_found_only_through_a_hidden_label_is_found_and_never_named(self) -> None:
        hidden = LabelMatch("http://x/coca-cola", "coke", "", 0, "skos:hiddenLabel", True)
        finding = NameFinding.of(self._USE, "mismatch", [hidden])
        assert finding.found and finding.stored == () and finding.iris == ()

    def test_similar_spellings_only_are_not_found(self) -> None:
        similar = LabelMatch("http://x/1", "Coca-Cola", "", 3, _APP)
        finding = NameFinding.of(self._USE, "mismatch", [similar])
        assert not finding.found and finding.stored == ("Coca-Cola",)


class TestSeveral:
    def test_the_rewrite_lists_the_names_and_lets_the_model_choose(self) -> None:
        from coa_serve.tier2.sparql.stored_labels import MislabeledName

        use = LabelUse(_APP, "ABC", "equals")
        matches = (LabelMatch("http://x/1", "ABC", "", 0, _APP), LabelMatch("http://x/2", "ABC Co (ABC)", "", 1, _APP))
        hint = MislabeledName(use, matches, "several").hint()
        assert "Decide which one the question means" in hint and "all of them" not in hint

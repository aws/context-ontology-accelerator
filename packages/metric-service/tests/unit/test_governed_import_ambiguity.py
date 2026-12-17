# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed-model import (ImportMetrics, and its dry run) refuses a definition that makes a question's term ambiguous.

Both routes run the same checks: a metric or segment that answers to a phrase another stored object (or another
document of the same import) answers to, with nothing telling them apart, is a typed 400 (dry run: ``valid: false``)
naming both objects and the phrase. A phrase shared where the value decides stays accepted, and ``replace`` never
collides with the object it replaces.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from coa_metrics.governed_store import NeptuneEnvelopeStore

from .test_governed_model_import_route import AFFINITY, IMPORT_ROUTE, SOURCE, _import, _send
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

VALIDATE_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
AMBIGUOUS = "ambiguous_term"
DUPLICATE = "duplicate_definition"


def _segment(base: str, name: str, **extra: Any) -> dict[str, Any]:
    """A copy of one demo segment under another name (and key), with ``extra`` members set on its document."""
    (first, *_) = [d for d in AFFINITY["documents"] if d["kind"] == "segment" and d["key"] == base]
    document = {**json.loads(json.dumps(first["document"])), "name": name, **extra}
    return {"kind": "segment", "key": name, "document": document}


def _metric(key: str, name: str, synonyms: list[str], agg: str = "COUNT") -> dict[str, Any]:
    document = {
        "name": name,
        "dataset": "housemates",
        "measure": {"agg": agg, "field": "housemates.housemate"},
        "aiContext": {"synonyms": synonyms},
    }
    return {"kind": "metric", "key": key, "document": document}


def _both(documents: list[dict[str, Any]], **overrides: Any) -> tuple[tuple[int, Any], tuple[int, Any]]:
    """The dry run and the import of the same documents."""
    body = {"dataSourceId": SOURCE["sourceId"], "documents": documents, "loss": [], **overrides}
    return _send("POST", VALIDATE_ROUTE, "N1", body), _send("POST", IMPORT_ROUTE, "N1", body)


def _stored() -> str:
    return repr(NeptuneEnvelopeStore(["N1"]).snapshot())


def _assert_refused(
    answers: tuple[tuple[int, Any], tuple[int, Any]], code: str, *named: str
) -> None:  # fmt: skip
    (v_status, validated), (i_status, imported) = answers
    assert (v_status, validated.get("valid"), validated.get("code")) == (200, False, code), validated
    assert (i_status, imported.get("code")) == (400, code), imported
    for text in named:
        assert text in validated["message"] and text in imported["message"], (text, validated, imported)


def test_a_segment_synonym_another_segment_of_the_entity_has_is_refused_by_both_routes() -> None:
    assert _import()[0] == 200
    before = _stored()
    claimed = _segment("genreAffinity", "genreFans", matching={"synonyms": ["Genre  Lovers"]})
    other = _segment("appAffinity", "appFans", matching={"synonyms": ["genre lovers"]})
    _assert_refused(_both([claimed, other]), AMBIGUOUS, "genreFans", "appFans", "genre lovers")
    assert _stored() == before


@pytest.mark.parametrize("stored_first", [True, False], ids=["genre-stored", "app-stored"])
def test_a_segment_synonym_against_a_stored_segment_is_refused_in_either_order(stored_first: bool) -> None:
    first = _segment("genreAffinity", "genreFans", matching={"synonyms": ["genre lovers"]})
    second = _segment("appAffinity", "appFans", matching={"synonyms": ["genre lovers"]})
    stored, incoming = (first, second) if stored_first else (second, first)
    assert _import(documents=[*AFFINITY["documents"], stored])[0] == 200
    before = _stored()
    _assert_refused(_both([incoming]), AMBIGUOUS, stored["document"]["name"], incoming["document"]["name"])
    assert _stored() == before


def test_one_preset_phrase_at_two_levels_over_one_value_class_is_refused() -> None:
    low = _segment("genreAffinity", "watchedGenre", presets={"love": {"minScore": "0.8"}})
    high = _segment("genreAffinity", "streamedGenre", presets={"love": {"minScore": "0.95"}})
    assert _import(documents=[*AFFINITY["documents"], low])[0] == 200
    _assert_refused(_both([high]), AMBIGUOUS, "watchedGenre", "streamedGenre", "love", "0.95", "0.8")


def test_one_preset_phrase_over_different_value_classes_is_accepted() -> None:
    genre = _segment("genreAffinity", "watchedGenre", presets={"love": {"minScore": "0.8"}})
    app = _segment("appAffinity", "usedApp", presets={"love": {"minScore": "0.95"}})
    validated, imported = _both([*AFFINITY["documents"], genre, app])
    assert validated == (200, {"valid": True})
    assert imported[0] == 200, imported


def test_a_replace_import_does_not_collide_with_what_it_replaces() -> None:
    claimed = _segment("genreAffinity", "genreFans", matching={"synonyms": ["genre lovers"]})
    assert _import(documents=[*AFFINITY["documents"], claimed])[0] == 200
    reworded = _segment("genreAffinity", "genreFans", matching={"synonyms": ["genre lovers"]}, description="d")
    validated, imported = _both([reworded], replace=True)
    assert validated == (200, {"valid": True})
    assert imported[0] == 200, imported


def test_metrics_with_the_same_synonym_and_different_definitions_are_ambiguous() -> None:
    assert _import()[0] == 200
    counted = _metric("M1", "housemateCount", ["comedy housemate count"])
    distinct = _metric("M2", "housemateTotal", ["Comedy  Housemate Count"], agg="COUNT_DISTINCT")
    _assert_refused(_both([counted, distinct]), AMBIGUOUS, "housemateCount", "housemateTotal", "comedy housemate count")
    assert _import(documents=[counted])[0] == 200
    _assert_refused(_both([distinct]), AMBIGUOUS, "housemateCount", "housemateTotal", "comedy housemate count")


def test_a_repeated_definition_sharing_a_phrase_is_a_duplicate_naming_the_stored_metric() -> None:
    assert _import()[0] == 200
    stored = _metric("M1", "housemateCount", ["comedy housemate count"])
    assert _import(documents=[stored])[0] == 200
    _assert_refused(
        _both([_metric("M2", "memberCount", ["comedy housemate count"])]), DUPLICATE, "housemateCount", "memberCount"
    )


def test_a_replace_import_of_a_metric_does_not_collide_with_itself() -> None:
    assert _import()[0] == 200
    stored = _metric("M1", "housemateCount", ["comedy housemate count"])
    assert _import(documents=[stored])[0] == 200
    validated, imported = _both([_metric("M1", "housemateCount", ["comedy housemate count", "members"])], replace=True)
    assert validated == (200, {"valid": True})
    assert imported[0] == 200, imported


def test_triggers_that_differ_only_by_inflection_are_one_phrase_for_the_matchers_own_lexicon() -> None:
    bought = _segment("genreAffinity", "firstShelf", matching={"triggers": ["bought"]})
    buy = _segment("genreAffinity", "secondShelf", matching={"triggers": ["buy"]})
    assert _import(documents=[*AFFINITY["documents"], bought])[0] == 200
    _assert_refused(_both([buy]), AMBIGUOUS, "firstShelf", "secondShelf", "trigger")


def test_metric_synonyms_that_differ_only_by_plural_are_one_phrase_for_the_matchers_own_lexicon() -> None:
    assert _import()[0] == 200
    singular = _metric("M1", "bilingualReach", ["bilingual viewer reach"])
    plural = _metric("M2", "bilingualMemberReach", ["bilingual viewers reach"], agg="COUNT_DISTINCT")
    _assert_refused(_both([singular, plural]), AMBIGUOUS, "bilingualReach", "bilingualMemberReach")


def test_a_write_without_a_lexicon_still_goes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_metrics import term_matching
    from coa_serve.tier1 import lexicon

    from .test_term_matching import failing

    monkeypatch.setattr(lexicon, "same_word", failing(OSError("Can't find model 'en_core_web_sm'")))
    monkeypatch.setattr(term_matching, "logger", MagicMock())  # not capture_logs: it would bind the cached logger
    term_matching._report_lexicon_unavailable.cache_clear()
    try:
        assert _import()[0] == 200
        singular = _metric("M1", "bilingualReach", ["bilingual viewer reach"])
        plural = _metric("M2", "bilingualMemberReach", ["bilingual viewers reach"], agg="COUNT_DISTINCT")
        validated, imported = _both([singular, plural])
        assert validated == (200, {"valid": True})
        assert imported[0] == 200, imported
    finally:
        term_matching._report_lexicon_unavailable.cache_clear()


def test_a_fixed_conditions_trigger_may_not_be_another_segments_name() -> None:
    assert _import()[0] == 200
    fixed = _segment("genreAffinity", "lateViewers")
    fixed["document"]["parameters"] = [fixed["document"]["parameters"][1]]  # the threshold only: no value to bind
    fixed["document"]["matching"] = {"triggers": ["genre affinity"]}
    text = fixed["document"]["body"]["sparql"]["text"]
    fixed["document"]["body"]["sparql"]["text"] = text.replace(
        "?genre", "<https://example.test/affinity/id/genre/comedy>"
    )
    _assert_refused(_both([fixed]), AMBIGUOUS, "lateViewers", "genreAffinity", "trigger")

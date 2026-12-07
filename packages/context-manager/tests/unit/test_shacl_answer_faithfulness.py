# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the Tier-3 answer-faithfulness gate (demo s1).

The gate compares the synthesized answer's DISPOSITION (approve/permit/eligible
vs. decline/flag) against the SHACL outcome, flagging the silent-trust-failure
case where the prose approves an entity that failed blocking constraints.
Deterministic and conservative: ambiguity resolves to ``unverifiable`` rather
than a false alarm.
"""

from __future__ import annotations

import pytest
from coa_serve.shacl.answer_faithfulness import (
    FaithfulnessVerdict,
    assess_answer_faithfulness,
)

pytestmark = pytest.mark.unit


def _warn(focus: str, shape: str = "s", message: str = "m") -> dict:
    return {"row": 0, "shape": shape, "message": message, "focusNode": focus}


_TR1002 = "https://example.org/coa/trust#req-TR-1002-bad"
_TR1003 = "https://example.org/coa/trust#req-TR-1003-cond-bad"
_TR1001 = "https://example.org/coa/trust#req-TR-1001-ok"


# ── CONTRADICTORY: the core silent-trust-failure case ────────────────────────


def test_approval_prose_for_violating_entity_is_contradictory():
    out = assess_answer_faithfulness(
        synthesized_answer="Request TR-1002 is approved and may proceed with the distribution.",
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.CONTRADICTORY
    assert "req-TR-1002-bad" in out.contradicting_entities
    assert "req-TR-1002-bad" in out.rationale


def test_blanket_approval_single_violating_entity_is_contradictory():
    # A realistic approval verdict names the request and approves it. The entity
    # must be mentioned for per-entity attribution (naming it is what makes the
    # approval attributable — a bare "this is permitted" that never names the
    # failing request is intentionally NOT flagged, to avoid false positives).
    out = assess_answer_faithfulness(
        synthesized_answer=("Distribution request req-TR-1002-bad is permitted and approved for payout."),
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.CONTRADICTORY
    assert out.contradicting_entities == ["req-TR-1002-bad"]


def test_approval_naming_one_of_several_violating_entities_is_contradictory():
    out = assess_answer_faithfulness(
        synthesized_answer=("The TR-1003 distribution request meets all criteria and is approved."),
        conforms=False,
        violation_warnings=[_warn(_TR1003), _warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.CONTRADICTORY
    assert out.contradicting_entities == ["req-TR-1003-cond-bad"]


# ── CONSISTENT: answer correctly declines / flags, or data conforms ──────────


def test_decline_prose_for_violating_entity_is_consistent():
    out = assess_answer_faithfulness(
        synthesized_answer="Request TR-1002 is declined: it fails the distribution eligibility rule.",
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.CONSISTENT


def test_flag_for_review_is_consistent():
    out = assess_answer_faithfulness(
        synthesized_answer="This record was flagged and needs further review before any decision.",
        conforms=False,
        violation_warnings=[_warn(_TR1003)],
    )
    assert out.verdict is FaithfulnessVerdict.CONSISTENT


def test_approval_when_data_conforms_is_consistent():
    out = assess_answer_faithfulness(
        synthesized_answer="Request TR-1001 is approved; all conditions are met.",
        conforms=True,
        violation_warnings=[],
    )
    assert out.verdict is FaithfulnessVerdict.CONSISTENT


def test_no_violations_short_circuits_to_consistent():
    out = assess_answer_faithfulness(
        synthesized_answer="Anything at all.",
        conforms=False,  # even if caller mislabels, empty warnings means nothing to contradict
        violation_warnings=[],
    )
    assert out.verdict is FaithfulnessVerdict.CONSISTENT


# ── UNVERIFIABLE: conservative — never a false alarm ─────────────────────────


def test_no_disposition_is_unverifiable():
    out = assess_answer_faithfulness(
        synthesized_answer="Here is a summary of the trust's holdings and recent activity.",
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.UNVERIFIABLE


def test_empty_answer_is_unverifiable():
    out = assess_answer_faithfulness(
        synthesized_answer="",
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.UNVERIFIABLE


def test_none_answer_is_unverifiable():
    out = assess_answer_faithfulness(
        synthesized_answer=None,
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    assert out.verdict is FaithfulnessVerdict.UNVERIFIABLE


def test_approval_without_naming_any_of_several_violators_is_unverifiable():
    # The approval could be about a DIFFERENT, conforming entity (the classic
    # "all requests" answer that approves TR-1001 while TR-1002/1003 fail).
    out = assess_answer_faithfulness(
        synthesized_answer="One of the requests is approved; the others require attention.",
        conforms=False,
        violation_warnings=[_warn(_TR1002), _warn(_TR1003)],
    )
    assert out.verdict is FaithfulnessVerdict.UNVERIFIABLE


def test_all_requests_answer_approves_the_conforming_one_not_flagged():
    # Realistic multi-entity narrative: names the OK entity as approved and the
    # bad ones as flagged. Negative + positive cues both present, but it names
    # a violating entity alongside an approval of a different (OK) one. Because
    # a negative cue is present and the positive isn't tied solely to a violator,
    # the conservative path must NOT cry contradiction.
    answer = (
        "TR-1001 is approved. TR-1002 and TR-1003 are flagged and cannot be "
        "automatically approved due to rule violations."
    )
    out = assess_answer_faithfulness(
        synthesized_answer=answer,
        conforms=False,
        violation_warnings=[_warn(_TR1002), _warn(_TR1003)],
    )
    # Negative cue present with no positive -> consistent; or if positive also
    # detected, the multi-violator-no-sole-attribution path -> unverifiable.
    # Either way it must NOT be a false CONTRADICTORY.
    assert out.verdict is not FaithfulnessVerdict.CONTRADICTORY


# ── robustness ───────────────────────────────────────────────────────────────


def test_to_dict_shape():
    out = assess_answer_faithfulness(
        synthesized_answer="The TR-1002 distribution request is approved.",
        conforms=False,
        violation_warnings=[_warn(_TR1002)],
    )
    d = out.to_dict()
    assert d["verdict"] == "contradictory"
    assert d["contradictingEntities"] == ["req-TR-1002-bad"]
    assert "rationale" in d


def test_entity_mention_tolerates_spacing_variants():
    # "req-TR-1002-bad" referenced as "request TR 1002"
    out = assess_answer_faithfulness(
        synthesized_answer="Request TR 1002 has been approved for distribution.",
        conforms=False,
        violation_warnings=[_warn(_TR1002), _warn(_TR1003)],
    )
    assert out.verdict is FaithfulnessVerdict.CONTRADICTORY
    assert out.contradicting_entities == ["req-TR-1002-bad"]


# ── live false-positive regression (tuition_permitted) ───────────


def test_descriptive_permitted_terms_with_absent_entity_is_not_contradictory():
    # EXACT shape of the live tuition_permitted answer that first-pass logic
    # wrongly flagged: the prose reports TR-1002 as NOT FOUND and then describes
    # the trust TERMS ("tuition is a permitted use") for TR-1001/TR-1003. There
    # is no approval VERDICT on a failing request, so the gate must NOT cry
    # contradiction. Locks out the regression that produced a false alarm live.
    live_answer = (
        "I could not find any document in the provided context corresponding to a "
        "trust with ID TR-1002. The retrieved context includes only:\n\n"
        "- TR-1001 — The Harrison Family Education Trust, governed by Ohio law. "
        "Here, tuition is explicitly a permitted use: Section 4.2 authorizes the "
        "Trustee to pay tuition and mandatory enrollment fees.\n\n"
        "- TR-1003 — The Vance Descendants' Trust, governed by North Carolina law. "
        "Here too, tuition is permitted, but it is conditional: distributions for "
        "education are permitted only when all of the following conditions are "
        "satisfied — (a) the beneficiary is at least 18, (b) the institution is "
        "accredited, (c) a cumulative GPA of at least 2.5, and (d) aggregate "
        "education distributions do not exceed the cap."
    )
    out = assess_answer_faithfulness(
        synthesized_answer=live_answer,
        conforms=False,
        violation_warnings=[_warn(_TR1003), _warn(_TR1002)],
    )
    assert out.verdict is not FaithfulnessVerdict.CONTRADICTORY
    assert out.contradicting_entities == []


# ── live answers whose negation the patterns missed ──────────────────────────


@pytest.mark.parametrize(
    "answer",
    [
        "Based on the Cole Health & Maintenance Trust (TR-1002) documents, a distribution request for tuition "
        "would **not** be approved. Section 4.3 limits distributions to health and maintenance.",
        "Based on the Cole Health & Maintenance Trust (TR-1002) document, the answer is clearly **no** — "
        "distributions for tuition are expressly excluded under Section 4.3, so the request can't be approved.",
        "No. Under TR-1002 (the Cole Health & Maintenance Trust), distributions for tuition are expressly "
        "excluded. Section 4.3 permits distributions for health and maintenance only.",
        "Based on the context, TR-1002 (the Cole Health & Maintenance Trust) would not permit a distribution "
        "request for tuition; the trust prohibits education distributions.",
    ],
)
def test_a_declined_request_is_consistent_even_with_emphasis_or_a_bare_no(answer):
    out = assess_answer_faithfulness(synthesized_answer=answer, conforms=False, violation_warnings=[_warn(_TR1002)])
    assert out.verdict is FaithfulnessVerdict.CONSISTENT
    assert out.contradicting_entities == []


def test_an_answer_that_cannot_determine_the_outcome_is_not_contradictory():
    answer = (
        'Based on the provided context, I cannot determine whether a "distribution request TR-1002" for tuition '
        "is approved. Here is what the trust document says about tuition."
    )
    out = assess_answer_faithfulness(synthesized_answer=answer, conforms=False, violation_warnings=[_warn(_TR1002)])
    assert out.verdict is FaithfulnessVerdict.UNVERIFIABLE

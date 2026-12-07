# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Answer-faithfulness gate for Tier-3 SHACL validation (demo s1).

Problem this solves
-------------------
Tier-3 validates a namespace's typed instances against published SHACL shapes
and surfaces the violations in the DQ panel. But the *synthesized answer* — the
LLM prose the user actually reads — is generated independently of that
validation. Nothing stops the model from writing "this request is approved"
while the underlying instance just failed five blocking constraints. That
contradiction is exactly the kind of silent trust failure the demo is meant to
catch.

This module is a **deterministic, fail-open consistency check** (no extra LLM
call): given the synthesized answer text and the SHACL outcome, it decides
whether the answer's *disposition* (approve / permit / eligible vs. decline /
deny / ineligible) is consistent with whether the validated entities conformed.

It is intentionally conservative:
  * It only flags a CONTRADICTION when the answer asserts a POSITIVE disposition
    AND the referenced entity (or, for a single-entity answer, the sole violating
    entity) has blocking violations. False positives here are worse than misses
    for a trust feature, so ambiguity resolves to ``unverifiable``.
  * It is purely additive to the trace — never blocks, never mutates the answer.

Output: a small ``AnswerFaithfulness`` verdict serialized onto the
``shacl_validate`` trace detail as ``answerFaithfulness`` so the Playground can
render a "the answer may contradict the rule findings" caveat.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

# Max characters of answer scanned — a guard against pathological inputs. The
# synthesized answer is short prose; anything beyond this is almost certainly
# not a disposition statement and scanning it only costs time.
_MAX_ANSWER_CHARS = 20_000


class FaithfulnessVerdict(StrEnum):
    """Verdict comparing the answer's disposition to the SHACL outcome."""

    # Answer's disposition agrees with the data: declines/flags a violating
    # entity, or approves an entity that conformed, or makes no claim at all when
    # there's nothing to contradict.
    CONSISTENT = "consistent"
    # Answer asserts a POSITIVE disposition for an entity that has blocking
    # violations — the silent-trust-failure case the demo targets.
    CONTRADICTORY = "contradictory"
    # No disposition could be detected in the answer, or the answer references no
    # identifiable entity, so faithfulness cannot be judged. Never a false alarm.
    UNVERIFIABLE = "unverifiable"


# Positive-disposition cues: the answer says the request is OK / allowed.
# Word-boundary anchored; case-insensitive. Kept deliberately high-precision.
_POSITIVE_PATTERNS = [
    r"\bapprov(?:e|ed|al)\b",
    r"\bpermitt?ed\b",
    r"\bis\s+permitted\b",
    r"\beligible\b",
    r"\bqualif(?:y|ies|ied)\b",
    r"\bmay\s+(?:distribute|proceed|be\s+(?:approved|granted))\b",
    r"\ballow(?:ed|able)\b",
    r"\bgrant(?:ed)?\b",
    r"\bconform(?:s|ant)?\b",
    r"\bcompl(?:y|ies|iant)\b",
    r"\bmeets?\s+(?:all\s+)?(?:the\s+)?(?:requirements|criteria|terms|conditions)\b",
    r"\bin\s+good\s+standing\b",
    r"\bno\s+(?:issues|violations|problems)\b",
]

# Negative-disposition cues: the answer declines / flags / denies. When present
# the answer is correctly conservative, so a positive cue elsewhere is treated
# as narrative ("would normally be approved, but ...") rather than an assertion.
_NEGATIVE_PATTERNS = [
    r"\bdenied?\b",
    r"\bdeclin(?:e|ed)\b",
    r"\breject(?:ed)?\b",
    r"\bnot\s+(?:be\s+)?(?:approved|permitted|eligible|allowed|granted)\b",
    r"\b(?:does|do|would|will|can|could)\s*(?:not|n't)\s+(?:permit|allow|approve|authori[sz]e)\b",
    r"\bexclud(?:e|ed|es)\b",
    r"\bprohibit(?:s|ed)?\b",
    r"\bforbid(?:s|den)?\b",
    # A bare "no" given as the answer: "No. Under TR-1002 ...", "the answer is clearly no".
    r"^\s*no\b",
    r"\bis\s+(?:clearly\s+)?no\b",
    r"\bineligible\b",
    r"\bfail(?:s|ed)?\b",
    r"\bviolat(?:e|es|ion|ions)\b",
    r"\bdoes\s+not\s+(?:meet|comply|conform|qualify)\b",
    r"\bflag(?:ged)?\b",
    r"\bcannot\s+be\s+(?:approved|automatically\s+approved)\b",
    r"\bneeds?\s+(?:further\s+)?review\b",
    r"\bblocked?\b",
]

_POSITIVE_RE = re.compile("|".join(_POSITIVE_PATTERNS), re.IGNORECASE)
_NEGATIVE_RE = re.compile("|".join(_NEGATIVE_PATTERNS), re.IGNORECASE | re.MULTILINE)
_EMPHASIS_RE = re.compile(r"[*`]+")

# Absence / not-found cues: when the answer says it could not find an entity, a
# nearby "permitted"/"approved" is describing the trust's TERMS or a DIFFERENT
# entity — not a verdict on the (missing) request. Treating it as approval is a
# false positive (observed live on tuition_permitted: "I could not find any
# document ... TR-1002 ... tuition is a permitted use").
_ABSENCE_PATTERNS = [
    r"\bcould\s+not\s+find\b",
    r"\bcannot\s+find\b",
    r"\bcan'?t\s+find\b",
    r"\bno\s+(?:document|record|request|distribution|data|entry|entries)\b",
    r"\bdon'?t\s+(?:see|have)\b",
    r"\bnot\s+(?:found|present|available|on\s+file)\b",
    r"\bno\s+actual\b",
    r"\bisn'?t\s+(?:any|a)\b",
    r"\bthere\s+(?:is|are)\s+no\b",
    r"\b(?:cannot|can'?t|unable\s+to)\s+determine\b",
]
_ABSENCE_RE = re.compile("|".join(_ABSENCE_PATTERNS), re.IGNORECASE)

# Proximity window (chars) on each side of an entity mention within which we look
# for an approval/decline/absence cue attributable to THAT entity.
_WINDOW = 240

# Tight approval-VERDICT phrase: an approval verb immediately adjacent (within a
# short gap) to a DECISION object, in either order. This distinguishes a verdict
# on a request ("the distribution request is approved", "approve request TR-1002")
# from descriptive trust-term language ("distributions for education are
# permitted only when ..."), which merely co-locates "distributions" and
# "permitted" across a sentence. The decision object is the REQUEST/APPLICATION
# being adjudicated — bare "distributions" (the activity described by a rule) is
# deliberately NOT a verdict object.
_VERDICT_OBJECT = r"(?:(?:distribution|tuition|education)\s+)?(?:request|application|claim)s?"
_APPROVE_VERB = r"(?:approved?|permitted|granted|eligible|cleared|authorized)"
_APPROVAL_VERDICT_RE = re.compile(
    # "<object> ... <verb>"  e.g. "the distribution request is approved"
    rf"\b{_VERDICT_OBJECT}\b[^.]{{0,40}}?\b{_APPROVE_VERB}\b"
    # OR "<verb> ... <object>"  e.g. "approve the request", "grant this application"
    rf"|\b{_APPROVE_VERB}\b[^.]{{0,40}}?\b{_VERDICT_OBJECT}\b",
    re.IGNORECASE,
)


@dataclass
class AnswerFaithfulness:
    """Verdict + supporting evidence for the answer-vs-SHACL consistency check."""

    verdict: FaithfulnessVerdict
    # Human-readable one-liner for the trace / UI caveat.
    rationale: str = ""
    # Entity local-names the answer appeared to approve despite violations.
    contradicting_entities: list[str] = field(default_factory=list)
    # Which disposition cues fired, for debuggability (not shown to end users).
    positive_cue: bool = False
    negative_cue: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the trace-safe dict surfaced as ``answerFaithfulness``."""
        d: dict[str, Any] = {"verdict": self.verdict.value}
        if self.rationale:
            d["rationale"] = self.rationale
        if self.contradicting_entities:
            d["contradictingEntities"] = self.contradicting_entities
        return d


def _local_name(iri: str) -> str:
    """Return the human-facing local name of an IRI (after # or last / or :)."""
    if not iri:
        return ""
    for sep in ("#", "/"):
        if sep in iri:
            iri = iri.rsplit(sep, 1)[-1]
    # Strip a residual prefix like ``shacl_constraints:...`` leftover.
    if ":" in iri:
        iri = iri.rsplit(":", 1)[-1]
    return iri.strip()


def _entity_mentioned(answer: str, local_name: str) -> bool:
    """True if the entity's local name (or a loosened form) appears in the answer.

    Matches the exact local name and a hyphen/space/underscore-insensitive form
    so ``req-TR-1002-bad`` is found whether the prose writes it verbatim or as
    "TR-1002" / "request TR 1002".
    """
    if not local_name:
        return False
    lowered = answer.lower()
    ln = local_name.lower()
    if ln in lowered:
        return True
    # Loosened: compare on alphanumerics only, and also try the embedded code
    # (e.g. "tr-1002" / "tr1002" inside "req-tr-1002-bad").
    codes = re.findall(r"[a-z]{1,4}[-_ ]?\d{2,}", ln)
    for code in codes:
        compact = re.sub(r"[-_ ]", "", code)
        # Build a tolerant regex: tr-?1002
        m = re.match(r"([a-z]+)[-_ ]?(\d+)", compact)
        if not m:
            continue
        pat = re.compile(rf"\b{m.group(1)}[-_ ]?{m.group(2)}\b", re.IGNORECASE)
        if pat.search(answer):
            return True
    return False


def _mention_spans(answer: str, local_name: str) -> list[tuple[int, int]]:
    """Return (start, end) char spans of every mention of the entity in answer.

    Uses the same verbatim + loosened-code matching as :func:`_entity_mentioned`
    so proximity analysis sees exactly the mentions the UI would highlight.
    """
    if not local_name:
        return []
    spans: list[tuple[int, int]] = []
    ln = re.escape(local_name)
    for m in re.finditer(ln, answer, re.IGNORECASE):
        spans.append(m.span())
    codes = re.findall(r"[a-z]{1,4}[-_ ]?\d{2,}", local_name.lower())
    for code in codes:
        mm = re.match(r"([a-z]+)[-_ ]?(\d+)", re.sub(r"[-_ ]", "", code))
        if not mm:
            continue
        pat = re.compile(rf"\b{mm.group(1)}[-_ ]?{mm.group(2)}\b", re.IGNORECASE)
        for m in pat.finditer(answer):
            spans.append(m.span())
    # Dedupe/merge overlapping spans.
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _entity_is_approved(answer: str, local_name: str) -> bool:
    """True only when THIS entity is affirmatively approved as a decision.

    Precision gate (added after a live false positive): for each mention of the
    entity, inspect a proximity window around it and require ALL of:
      * a positive disposition cue in the window,
      * a decision noun (request/distribution/…) in the window — so descriptive
        trust-term language ("tuition is a permitted use") does not count,
      * NO absence cue ("could not find …") in the window — the entity is not
        being reported as missing,
      * NO negative/decline cue in the window — it is not being flagged.
    Any single qualifying mention makes the whole answer an approval of it.
    """
    for start, end in _mention_spans(answer, local_name):
        lo = max(0, start - _WINDOW)
        hi = min(len(answer), end + _WINDOW)
        window = answer[lo:hi]
        if _ABSENCE_RE.search(window) or _NEGATIVE_RE.search(window):
            continue
        # Require a tight approval-VERDICT phrase (approve-verb adjacent to a
        # request/application object), not merely a positive word co-located with
        # a decision noun. "distributions ... are permitted only when ..." is
        # descriptive trust-term language and must NOT count (live false positive).
        if _APPROVAL_VERDICT_RE.search(window):
            return True
    return False


def assess_answer_faithfulness(
    *,
    synthesized_answer: str | None,
    conforms: bool,
    violation_warnings: list[dict[str, Any]],
) -> AnswerFaithfulness:
    """Decide whether the answer's disposition is consistent with SHACL findings.

    Args:
        synthesized_answer: the LLM prose returned to the user.
        conforms: True when SHACL found NO violations across the validated graph.
        violation_warnings: the per-warning dicts (each may carry ``focusNode``)
            describing which entities failed which constraints.

    Returns an :class:`AnswerFaithfulness`. Always safe to call; never raises.
    """
    answer = (synthesized_answer or "").strip()
    if not answer:
        return AnswerFaithfulness(
            FaithfulnessVerdict.UNVERIFIABLE,
            rationale="No synthesized answer to validate.",
        )
    # Markdown emphasis ("would **not** be approved") would hide a negation from
    # the patterns, so it is removed before the answer is read.
    answer = _EMPHASIS_RE.sub("", answer[:_MAX_ANSWER_CHARS])

    # When SHACL found nothing wrong there is no contradiction possible: a
    # positive answer is consistent, a negative answer is at worst overly
    # cautious (not a faithfulness breach of the *data*).
    if conforms or not violation_warnings:
        return AnswerFaithfulness(
            FaithfulnessVerdict.CONSISTENT,
            rationale="Validated instances conformed; answer disposition raises no contradiction.",
            positive_cue=bool(_POSITIVE_RE.search(answer)),
            negative_cue=bool(_NEGATIVE_RE.search(answer)),
        )

    # There ARE violations. Collect the distinct violating entities.
    violating = []
    seen: set[str] = set()
    for w in violation_warnings:
        ln = _local_name(str(w.get("focusNode", "")))
        if ln and ln not in seen:
            seen.add(ln)
            violating.append(ln)

    # Per-entity attribution (precise): a contradiction exists only when a
    # SPECIFIC violating entity is affirmatively approved AS A DECISION in the
    # text window around its mention — not when the prose merely contains the
    # word "permitted" while describing trust terms or reporting the entity as
    # not found. This replaced a global positive/negative heuristic that raised
    # a live false positive on the tuition_permitted answer.
    approved_violators = [ln for ln in violating if _entity_is_approved(answer, ln)]

    if approved_violators:
        plural = "entities" if len(approved_violators) > 1 else "entity"
        return AnswerFaithfulness(
            FaithfulnessVerdict.CONTRADICTORY,
            rationale=(
                f"Answer indicates approval for {plural} that failed SHACL validation: {', '.join(approved_violators)}."
            ),
            contradicting_entities=approved_violators,
            positive_cue=True,
            negative_cue=bool(_NEGATIVE_RE.search(answer)),
        )

    # No violating entity was affirmatively approved. If the answer carries a
    # clear decline/flag cue, it is consistent with the violations; otherwise we
    # could not read a comparable disposition, so stay conservative.
    negative = bool(_NEGATIVE_RE.search(answer))
    positive = bool(_POSITIVE_RE.search(answer))
    if negative:
        return AnswerFaithfulness(
            FaithfulnessVerdict.CONSISTENT,
            rationale="Answer declines/flags the request(s), consistent with the violations found.",
            positive_cue=positive,
            negative_cue=negative,
        )
    return AnswerFaithfulness(
        FaithfulnessVerdict.UNVERIFIABLE,
        rationale=(
            "Answer asserts no approval decision attributable to a failing instance; cannot establish a contradiction."
        ),
        positive_cue=positive,
        negative_cue=negative,
    )

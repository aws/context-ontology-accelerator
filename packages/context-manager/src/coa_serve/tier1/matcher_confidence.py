# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a Tier 1 answer says about who read the question.

A question the rule-based matcher shapes is read the same way every time; one a language model shapes is read by a
model whose proposal was confirmed against the catalog, but it is not deterministic. The answer says which matcher read
the question (``metadata.matcher``), and a model-read answer reports a confidence below 1.0 so a caller never takes it
for a deterministic one. ``TIER1_LLM_MATCH_CONFIDENCE`` sets that value (above 0, below 1; default 0.9).
"""

from __future__ import annotations

from coa_serve.models import ConfidenceScore, QueryResult
from coa_serve.timeouts import env_fraction

LLM_CONFIDENCE_SETTING = "TIER1_LLM_MATCH_CONFIDENCE"
DEFAULT_LLM_CONFIDENCE = 0.9
LLM_MATCHER = "llm"


def llm_match_confidence() -> float:
    """The confidence of an answer a model read: ``TIER1_LLM_MATCH_CONFIDENCE``, default 0.9."""
    return env_fraction(LLM_CONFIDENCE_SETTING, DEFAULT_LLM_CONFIDENCE)


def mark_matcher(result: QueryResult, matched_by: str) -> QueryResult:
    """``result`` saying which matcher read the question; a model-read answer is capped below 1.0."""
    if not matched_by:
        return result
    update: dict[str, object] = {"metadata": {**(result.metadata or {}), "matcher": matched_by}}
    if matched_by == LLM_MATCHER:
        rationale = f"{result.confidence.rationale}; the question was read by a language model".lstrip("; ")
        score = min(result.confidence.score, llm_match_confidence())
        update["confidence"] = ConfidenceScore(score=score, rationale=rationale)
    return result.model_copy(update=update)

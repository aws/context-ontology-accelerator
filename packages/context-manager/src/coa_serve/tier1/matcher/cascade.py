# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The cascade matcher mode: the deterministic matcher first, the LLM matcher only when it declines.

The spaCy matcher answers in milliseconds and with no model cost, so it always goes first; the
model call (seconds) is paid only for a question it could not shape. A *final* decline — a shape
Tier 1 refuses whoever reads it (OR, ranking, an ambiguous negation scope) — is returned as is:
the fallback could only add latency or a wrong answer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import structlog

from coa_serve.exceptions import raised_at
from coa_serve.tier1.matcher.base import EntityQuestion, MatchDecline, Matcher, MatchResult, match_entities
from coa_serve.tier1.matcher.timing import MatchTiming, measuring
from coa_serve.tier1.metric_types import MetricDefinition, ResolvedCall
from coa_serve.tier1.values import ValueResolver

logger = structlog.get_logger(__name__)


class CascadeMatcher:
    """:class:`~coa_serve.tier1.matcher.base.Matcher`: ``primary`` first, ``fallback`` on a non-final decline."""

    def __init__(self, primary: Matcher, fallback: Matcher) -> None:
        """Bind the two modes: ``primary`` (deterministic, cheap) is always asked first."""
        self._primary = primary
        self._fallback = fallback

    @property
    def primary(self) -> Matcher:
        """The deterministic matcher, asked first."""
        return self._primary

    @property
    def fallback(self) -> Matcher:
        """The matcher asked only when ``primary`` declines non-finally."""
        return self._fallback

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """The primary's call; else, unless its decline is final, the fallback's call or decline."""
        first = await self._primary.match(question, definitions, values, language)
        if isinstance(first, ResolvedCall) or first.final:
            return first
        logger.info("tier1_matcher_fallback", metrics=len(first.metrics))  # the reason quotes the question
        try:
            second = await self._fallback.match(question, definitions, values, language)
        except Exception as e:  # defensive: a fallback breaking the contract still keeps the deterministic decline
            logger.warning(
                "tier1_matcher_fallback_error",
                matcher=type(self._fallback).__name__,
                error=type(e).__name__,
                raised_at=raised_at(e),
            )
            return first
        return _combine(first, second)

    async def match_many(
        self,
        question: str,
        entities: Sequence[EntityQuestion],
        language: str,
        timings: Sequence[MatchTiming],
    ) -> list[MatchResult]:
        """``match`` for every entity, with one fallback read for all the entities the primary declined.

        The primary reads each entity (milliseconds each); the entities it declined, unless finally, go to the fallback
        together, so a fallback that reads several at once (the model matcher) is asked once, not once per entity.
        """
        firsts: list[MatchResult] = []
        for entity, timing in zip(entities, timings, strict=True):
            with measuring(timing):
                firsts.append(await self._primary.match(question, entity.definitions, entity.values, language))
        pending = [(i, r) for i, r in enumerate(firsts) if isinstance(r, MatchDecline) and not r.final]
        if not pending:
            return firsts
        for i, first in pending:
            logger.info("tier1_matcher_fallback", entity=entities[i].entity, metrics=len(first.metrics))
        try:
            seconds = await match_entities(
                self._fallback, question, [entities[i] for i, _ in pending], language, [timings[i] for i, _ in pending]
            )
        except Exception as e:  # defensive: a fallback breaking the contract still keeps the deterministic declines
            logger.warning(
                "tier1_matcher_fallback_error",
                matcher=type(self._fallback).__name__,
                error=type(e).__name__,
                raised_at=raised_at(e),
            )
            return firsts
        results = list(firsts)
        for (i, first), second in zip(pending, seconds, strict=True):
            results[i] = _combine(first, second)
        return results


def _combine(first: MatchDecline, second: MatchResult) -> MatchResult:
    """The fallback's result after the primary's decline ``first``."""
    # The model's reading of the subject is not used here: in cascade mode the rule-based parse names it.
    if isinstance(second, ResolvedCall):
        return replace(second, subjects=None)
    # Both declined: keep the fallback's reason, and every metric either one recognised.
    metrics = tuple(dict.fromkeys((*second.metrics, *first.metrics)))
    return replace(second, reason=f"{first.reason}; then {second.reason}", metrics=metrics, subjects=None)


__all__ = ["CascadeMatcher", "MatchDecline"]

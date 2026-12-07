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
from coa_serve.tier1.matcher.base import MatchDecline, Matcher, MatchResult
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
        if isinstance(second, ResolvedCall):
            return second
        # Both declined: the fallback's decline, with both reasons (primary first) and every metric either recognised.
        metrics = tuple(dict.fromkeys((*second.metrics, *first.metrics)))
        return replace(second, reason=f"{first.reason}; then {second.reason}", metrics=metrics)


__all__ = ["CascadeMatcher", "MatchDecline"]

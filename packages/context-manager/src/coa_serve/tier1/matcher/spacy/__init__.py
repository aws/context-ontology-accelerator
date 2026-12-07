# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The spaCy matcher mode: deterministic shaping from the model's parse and the lexicon.

Its gazetteer, the ``MetricRegistry``, is rebuilt from the definitions on every call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace

from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import MatchDecline, MatchResult
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match, warm_up
from coa_serve.tier1.metric_types import MetricDefinition, ResolvedCall
from coa_serve.tier1.values import ValueResolver


def build_registry(definitions: Sequence[MetricDefinition], resolver: ValueResolver) -> MetricRegistry | None:
    """Assemble a registry from ONE group of ``fragment_serve.group_definitions``, or None if empty."""
    registry: MetricRegistry | None = None
    for d in definitions:
        if d.fragment is None or d.member_space is None:
            continue
        if registry is None:
            registry = MetricRegistry(d.member_space, resolver)
        # The author's synonyms are the metric's own phrasings ("bought", "purchased") —
        # declared predicates, so an unknown verb never stands in for one.
        synonyms = tuple(s for s in d.synonyms if s)
        registry.add(d.fragment, triggers=synonyms, vocabulary=(d.description, *synonyms))
    return registry


class SpacyMatcher:
    """:class:`~coa_serve.tier1.matcher.base.Matcher` over spaCy and the language's lexicon."""

    name = "spacy"

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Shape ``question`` in a worker thread: spaCy tagging is CPU-bound."""
        return await asyncio.to_thread(self.match_sync, question, definitions, values, language)

    def match_sync(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Shape ``question``; a language without a lexicon declines rather than being read as another."""
        if not lexicon.available(language):
            return MatchDecline(f"no lexicon for language {language!r}")
        with lexicon.using(language):
            registry = build_registry(definitions, values)
            if registry is None:
                return MatchDecline("no fragment metrics")
            result = match(question, registry)
            return replace(result, matched_by="spacy") if isinstance(result, ResolvedCall) else result


__all__ = ["MetricRegistry", "SpacyMatcher", "build_registry", "match", "warm_up"]

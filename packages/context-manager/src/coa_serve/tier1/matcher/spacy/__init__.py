# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The spaCy matcher mode: deterministic shaping from the model's parse and the lexicon.

The registry (``MetricRegistry``) is this mode's gazetteer — trigger phrases, presets and
the author's vocabulary per metric — built from the definitions on every call.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import replace

from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import MatchDecline, MatchResult
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match, warm_up
from coa_serve.tier1.matcher.timing import note_spacy
from coa_serve.tier1.metric_types import MetricDefinition, ResolvedCall
from coa_serve.tier1.values import ValueResolver


def build_registry(definitions: Sequence[MetricDefinition], resolver: ValueResolver) -> MetricRegistry | None:
    """Assemble a registry from a namespace's fragment metrics, or None if there is no member space.

    Expects ONE group from ``fragment_serve.group_definitions`` (same member space + data
    source); the registry takes that member space and registers every fragment on it (name +
    preset phrases become triggers). A definition with a member space and no fragment (an entity whose only
    segments are member-field values) gives the registry its space and registers nothing.
    """
    registry: MetricRegistry | None = None
    for d in definitions:
        if d.member_space is None:
            continue
        if registry is None:
            registry = MetricRegistry(d.member_space, resolver)
        if d.fragment is None:  # a member space with no condition of its own: its member-field values still match
            continue
        # A governed segment declares its triggers apart from its synonyms; a legacy fragment's
        # synonyms are its own phrasings ("bought", "purchased"), so they are its triggers too.
        # Either way they are declared predicates, so an unknown verb never stands in for one.
        synonyms = tuple(s for s in d.synonyms if s)
        triggers = tuple(t for t in d.triggers if t) or synonyms
        registry.add(
            d.fragment,
            triggers=triggers,
            vocabulary=(d.description, *synonyms),
            fixed_aliases=synonyms,
            synonyms=synonyms,
        )
    return registry


class SpacyMatcher:
    """:class:`~coa_serve.tier1.matcher.base.Matcher` over spaCy and the language's lexicon."""

    name = "spacy"

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Shape ``question`` in a worker thread: spaCy tagging is CPU-bound."""
        started = time.perf_counter()
        try:
            return await asyncio.to_thread(self.match_sync, question, definitions, values, language)
        finally:
            note_spacy(started)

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

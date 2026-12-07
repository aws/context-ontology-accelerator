# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier-1 matchers: question → ``ResolvedCall``, one sub-package per mode.

- ``spacy``: deterministic, from spaCy's parse plus the per-language lexicon.
- ``llm``: a model proposes the intent over the governed catalog; a deterministic grounder
  validates it and declines on anything unconfirmed. The model never writes SQL.
- ``cascade``: ``spacy`` first; ``llm`` only on a decline that is not final.

A new mode is a sub-package with a :class:`Matcher` class registered in :func:`get_matcher`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from coa_serve.tier1.matcher.base import MatchDecline, Matcher, MatchResult

if TYPE_CHECKING:
    from coa_serve.clients.base import LLMClient

MODES = ("spacy", "llm", "cascade")
# The mode needing no model client: the fallback of a bare ``get_matcher()``. The deployed default
# (``cascade``) is ``Config.tier1_matcher_mode``, which the service passes with its LLM client.
DEFAULT_MODE = "spacy"
# How the trace and the answer's rationale name each mode's stage to a reader; only ``spacy`` is deterministic.
STAGES = {"spacy": "spaCy (deterministic)", "llm": "LLM matcher"}
DETERMINISTIC_MATCHERS = frozenset({"spacy"})


def get_matcher(
    mode: str = DEFAULT_MODE,
    *,
    llm: LLMClient | None = None,
    model_id: str | None = None,
    guardrail_id_provider: Callable[[], str] | None = None,
) -> Matcher:
    """The matcher for ``mode`` (imported on first use, so an unused mode's dependencies never load).

    ``llm`` is required by, and with ``model_id`` and ``guardrail_id_provider`` only used by, the
    ``llm`` and ``cascade`` modes; the provider returns the deployment's input guardrail id on every call.
    """
    if mode == "spacy":
        from coa_serve.tier1.matcher.spacy import SpacyMatcher

        return SpacyMatcher()
    if mode in ("llm", "cascade"):
        if llm is None:
            raise ValueError(f"matcher mode {mode!r} needs an LLM client")
        from coa_serve.tier1.matcher.llm import LLMIntentExtractor, LLMMatcher

        model = LLMMatcher(LLMIntentExtractor(llm, model_id=model_id, guardrail_id_provider=guardrail_id_provider))
        if mode == "llm":
            return model
        from coa_serve.tier1.matcher.cascade import CascadeMatcher
        from coa_serve.tier1.matcher.spacy import SpacyMatcher

        return CascadeMatcher(SpacyMatcher(), model)
    raise ValueError(f"unknown matcher mode {mode!r}; available: {', '.join(MODES)}")


__all__ = [
    "DEFAULT_MODE",
    "DETERMINISTIC_MATCHERS",
    "MODES",
    "STAGES",
    "MatchDecline",
    "MatchResult",
    "Matcher",
    "get_matcher",
]

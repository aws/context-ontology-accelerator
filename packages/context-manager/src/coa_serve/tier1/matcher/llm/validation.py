# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The check every LLM matcher call must pass before anything composes it.

The check that reads a model's call against the question (every value, number and word accounted for) is not in
this release. Nothing can yet confirm a model's reading, so
:class:`GroundedMatcher` declines before the model is called: ``serve_tier1_llm_matcher`` on answers only what
the spaCy matcher answers, and never pays for a model call. The orchestrator wraps the LLM matcher in it (the
``cascade`` fallback, or an ``llm`` primary); ``get_matcher`` returns the bare matchers.
"""

from __future__ import annotations

from collections.abc import Sequence

import structlog

from coa_serve.tier1.matcher.base import MatchDecline, Matcher, MatchResult
from coa_serve.tier1.metric_types import MetricDefinition
from coa_serve.tier1.values import ValueResolver

logger = structlog.get_logger(__name__)

NOT_IN_THIS_RELEASE = "the LLM matcher's reading check is not in this release: no model call is answered"


class GroundedMatcher:
    """A model-backed matcher that fails closed: it declines every question without calling the model."""

    def __init__(self, inner: Matcher) -> None:
        """Wrap the model-backed matcher (kept, never called, so the wiring stays as it will be)."""
        self._inner = inner
        self.name = getattr(inner, "name", type(inner).__name__)

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """A decline, before any model call: nothing in this release checks a model's reading."""
        logger.info("tier1_llm_call_refused", reason_code="not_in_this_release")
        return MatchDecline(NOT_IN_THIS_RELEASE)

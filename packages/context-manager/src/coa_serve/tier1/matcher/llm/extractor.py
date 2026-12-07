# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Asks a model for the intent of a question."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

import structlog

from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.llm.catalog import MetricCatalog
from coa_serve.tier1.matcher.llm.intent import ProposedIntent
from coa_serve.tier1.matcher.llm.parser import parse_intent
from coa_serve.tier1.matcher.llm.prompt import SYSTEM_PROMPT, PromptBuilder
from coa_serve.tier1.values import ValueResolver

if TYPE_CHECKING:
    from coa_serve.clients.base import LLMClient

logger = structlog.get_logger(__name__)


class IntentExtractor(Protocol):
    """Proposes an intent for a question over a catalog (the matcher's only model-facing seam)."""

    async def extract(
        self, question: str, catalog: MetricCatalog, values: ValueResolver, language: str
    ) -> ProposedIntent | MatchDecline:
        """The proposed intent, or a decline (blocked, truncated or malformed reply)."""
        ...


class LLMIntentExtractor:
    """:class:`IntentExtractor` over any :class:`~coa_serve.clients.base.LLMClient` (Bedrock in production)."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        prompts: PromptBuilder | None = None,
        model_id: str | None = None,
        max_tokens: int = 2048,
        guardrail_id_provider: Callable[[], str] | None = None,
    ) -> None:
        """Bind the client.

        ``model_id`` overrides the client's default model for this matcher.
        ``guardrail_id_provider`` returns the deployment's input guardrail id, read live on every
        call like Tiers 2 and 3 (``""`` = no guardrail configured).
        """
        self._llm = llm
        self._prompts = prompts or PromptBuilder()
        self._model_id = model_id
        self._max_tokens = max_tokens
        self._guardrail_id_provider = guardrail_id_provider

    async def extract(
        self, question: str, catalog: MetricCatalog, values: ValueResolver, language: str
    ) -> ProposedIntent | MatchDecline:
        """One call asking for deterministic sampling (temperature 0, top_p 0).

        A model that rejects those parameters (the default query model rejects both) runs with its own sampling,
        so the same question can be read differently on another run; what is answered still passes the same
        checks (``validate_call``, ``check_wording``).

        The question travels only as ``guard_content``: with a guardrail it is the block the
        guardrail scores for prompt attacks; without one the client sends it as plain text.
        """
        guardrail_id = (self._guardrail_id_provider() or None) if self._guardrail_id_provider else None
        result = await self._llm.converse(
            self._prompts.build(catalog, values, language, question),
            system=SYSTEM_PROMPT,
            guardrail_id=guardrail_id,
            max_tokens=self._max_tokens,
            temperature=0,
            top_p=0,
            guard_content=question,
            model_id=self._model_id,
        )
        if result.guardrail_blocked:
            return MatchDecline("guardrail blocked the question")
        if result.truncated:
            logger.warning("llm_matcher_truncated", max_tokens=self._max_tokens)
            return MatchDecline("model reply truncated")
        return parse_intent(result.text)

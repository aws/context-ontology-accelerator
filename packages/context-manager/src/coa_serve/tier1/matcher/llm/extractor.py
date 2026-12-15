# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Asks a model for the intent of a question."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Protocol

import structlog

from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.llm.catalog import MetricCatalog
from coa_serve.tier1.matcher.llm.intent import ProposedIntent, ProposedReadings
from coa_serve.tier1.matcher.llm.parser import parse_intent, parse_readings
from coa_serve.tier1.matcher.llm.prompt import ENTITIES_SYSTEM_PROMPT, SYSTEM_PROMPT, PromptBuilder
from coa_serve.tier1.values import ValueResolver

if TYPE_CHECKING:
    from coa_serve.clients.base import LLMClient

logger = structlog.get_logger(__name__)

MAX_BATCH_TOKENS = 8192
"""The most output tokens one several-entity read asks for: under the output limit of the default model family. A model
with a lower limit needs ``max_batch_tokens`` set below it."""


class IntentExtractor(Protocol):
    """Proposes an intent for a question over a catalog (the matcher's only model-facing seam)."""

    async def extract(
        self, question: str, catalog: MetricCatalog, values: ValueResolver, language: str
    ) -> ProposedIntent | MatchDecline:
        """The proposed intent, or a decline (blocked, truncated or malformed reply)."""
        ...


class EntitiesIntentExtractor(IntentExtractor, Protocol):
    """An :class:`IntentExtractor` that can also read a question against several entities in one model call."""

    async def extract_entities(
        self, question: str, entities: Sequence[tuple[str, MetricCatalog, ValueResolver]], language: str
    ) -> ProposedReadings | MatchDecline:
        """One reading per entity the question can be about, or a decline of the whole read."""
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
        max_batch_tokens: int = MAX_BATCH_TOKENS,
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
        self._max_batch_tokens = max(max_tokens, max_batch_tokens)
        self._guardrail_id_provider = guardrail_id_provider

    async def extract(
        self, question: str, catalog: MetricCatalog, values: ValueResolver, language: str
    ) -> ProposedIntent | MatchDecline:
        """One deterministic-as-possible call (temperature 0)."""
        text = await self._converse(
            question, self._prompts.build(catalog, values, language, question), SYSTEM_PROMPT, 1
        )
        return text if isinstance(text, MatchDecline) else parse_intent(text)

    async def extract_entities(
        self, question: str, entities: Sequence[tuple[str, MetricCatalog, ValueResolver]], language: str
    ) -> ProposedReadings | MatchDecline:
        """One call for every entity: the catalog lists them all, the reply reads the question against each."""
        prompt = self._prompts.build_entities(entities, language, question)
        text = await self._converse(question, prompt, ENTITIES_SYSTEM_PROMPT, len(entities))
        return text if isinstance(text, MatchDecline) else parse_readings(text)

    async def _converse(self, question: str, prompt: str, system: str, readings: int) -> str | MatchDecline:
        """The model's reply text, or a decline when it was blocked or cut short.

        ``readings`` is how many entity readings the reply may hold: each gets the token budget one reading has, up to
        ``max_batch_tokens`` in all (a model rejects a request above its own output limit, which would decline every
        entity on every call; a reply cut short at the cap declines as truncated instead).
        The question travels only as ``guard_content``: with a guardrail it is the block the guardrail scores for
        prompt attacks; without one the client sends it as plain text.
        """
        guardrail_id = (self._guardrail_id_provider() or None) if self._guardrail_id_provider else None
        max_tokens = min(self._max_tokens * max(1, readings), self._max_batch_tokens)
        result = await self._llm.converse(
            prompt,
            system=system,
            guardrail_id=guardrail_id,
            max_tokens=max_tokens,
            temperature=0,
            top_p=0,
            guard_content=question,
            model_id=self._model_id,
        )
        if result.guardrail_blocked:
            return MatchDecline("guardrail blocked the question")
        if result.truncated:
            logger.warning("llm_matcher_truncated", max_tokens=max_tokens)
            return MatchDecline("model reply truncated")
        return result.text

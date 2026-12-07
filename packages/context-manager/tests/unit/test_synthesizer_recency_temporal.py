# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Synthesizer-level tests for Fix 4 (recency boost) and Fix 7 (relative time).

Fix 7 fails without the temporal requirement in the system instruction; Fix 4
fails without the recency reorder at the ``synthesize`` entry.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from coa_serve.clients.base import ConverseResult
from coa_serve.tier3.synthesizer import (
    _SYSTEM_INSTRUCTION_BASE,
    _TEMPORAL_RELATION_REQUIREMENT,
    Synthesizer,
)
from coa_serve.tier3.vector_retriever import ChunkResult

pytestmark = pytest.mark.unit


def _synth() -> tuple[Synthesizer, AsyncMock]:
    bedrock = AsyncMock()
    bedrock.converse.return_value = ConverseResult(text="Answer. [CONFIDENCE: 0.9]")
    return Synthesizer(bedrock, guardrail_id="gr-123"), bedrock


def _chunk(name: str, text: str, cid: str, score: float) -> ChunkResult:
    return ChunkResult(
        chunk_id=cid,
        text=text,
        source_doc=name,
        relevance_score=score,
        source_doc_name=name,
    )


# --- Fix 7: relative-time resolution instruction -------------------------------


def test_temporal_requirement_in_base_instruction():
    assert _TEMPORAL_RELATION_REQUIREMENT in _SYSTEM_INSTRUCTION_BASE


def test_temporal_requirement_in_built_instruction():
    instruction = Synthesizer._build_system_instruction(Synthesizer.__new__(Synthesizer), nonce="abc123", marker="MK")
    assert "time relationship stated in the context" in instruction
    # The markers must be named so the model is told NOT to emit them for a stated relation.
    assert "[NO_ANSWER]" in instruction and "[INSUFFICIENT_CONTEXT]" in instruction


def test_temporal_requirement_mentions_relative_fallback():
    assert "relative expression itself" in _TEMPORAL_RELATION_REQUIREMENT


# --- Fix 4: recency boost reaches the prompt -----------------------------------


def test_synthesize_boosts_newest_document_into_prompt_order():
    synth, bedrock = _synth()
    # Older filing has the higher similarity score and leads the input list.
    chunks = [
        _chunk("report__2022_Q3_ACME.pdf", "OLDERBODY", "old", 0.9),
        _chunk("report__2023_Q3_ACME.pdf", "NEWERBODY", "new", 0.5),
    ]
    asyncio.run(synth.synthesize("gross margin in the most recent 10-Q", chunks, []))
    prompt = bedrock.converse.call_args.kwargs["prompt"]
    assert prompt.index("NEWERBODY") < prompt.index("OLDERBODY")


def test_synthesize_preserves_order_without_latest_intent():
    synth, bedrock = _synth()
    chunks = [
        _chunk("report__2022_Q3_ACME.pdf", "OLDERBODY", "old", 0.9),
        _chunk("report__2023_Q3_ACME.pdf", "NEWERBODY", "new", 0.5),
    ]
    asyncio.run(synth.synthesize("what was gross margin in 2022", chunks, []))
    prompt = bedrock.converse.call_args.kwargs["prompt"]
    # No recency intent: similarity order (older first) is untouched.
    assert prompt.index("OLDERBODY") < prompt.index("NEWERBODY")

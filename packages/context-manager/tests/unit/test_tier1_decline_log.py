# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Tier 1 decline is logged by what declined, never by its reason text, which quotes the question.

The cascade's combined reason ("<first>; then <second>") carries the LLM reason ``tier1_llm_call_refused`` keeps out
of the log, so neither the cascade nor the fragment path logs a reason. The caller still gets it.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
import structlog
from coa_serve.tier1 import fragment_serve
from coa_serve.tier1.matcher import cascade
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.cascade import CascadeMatcher

pytestmark = pytest.mark.unit

_SECRET = "Zyxwerty Holdings"
_QUESTION = f"revenue of {_SECRET}"


class _Declines:
    def __init__(self, reason: str) -> None:
        self.decline = MatchDecline(reason, metrics=("revenue",))

    async def match(self, question, definitions, values, language):
        return self.decline


def _cascade() -> CascadeMatcher:
    return CascadeMatcher(_Declines(f"unknown term {_SECRET!r}"), _Declines(f"the call drops {_SECRET!r}"))


async def _logged(monkeypatch, module, call) -> tuple[object, list[dict]]:
    # Its own processors and level: the global config may cache loggers or filter debug, by test order.
    capture = structlog.testing.LogCapture()
    level = structlog.make_filtering_bound_logger(logging.DEBUG)
    monkeypatch.setattr(module, "logger", structlog.wrap_logger(None, processors=[capture], wrapper_class=level))
    result = await call()
    return result, capture.entries


def _quotes_the_question(events: list[dict]) -> bool:
    return any(_SECRET in str(value) for event in events for value in event.values())


async def test_the_cascade_fallback_log_never_quotes_the_question(monkeypatch) -> None:
    result, logs = await _logged(monkeypatch, cascade, lambda: _cascade().match(_QUESTION, [], MagicMock(), "en"))
    events = [e for e in logs if e["event"] == "tier1_matcher_fallback"]
    assert [e.get("metrics") for e in events] == [1]
    assert not _quotes_the_question(events)
    assert isinstance(result, MatchDecline) and _SECRET in result.reason  # the caller still gets the reason


async def test_the_fragment_decline_log_never_quotes_the_question(monkeypatch) -> None:
    async def resolve():
        return await fragment_serve.resolve_or_decline(_QUESTION, [], MagicMock(capped=()), matcher=_cascade())

    result, logs = await _logged(monkeypatch, fragment_serve, resolve)
    events = [e for e in logs if e["event"] == "fragment_match_declined"]
    assert [(e.get("final"), e.get("metrics")) for e in events] == [(False, 1)]
    assert not _quotes_the_question(events)
    assert isinstance(result, fragment_serve.FragmentDecline) and _SECRET in result.reason

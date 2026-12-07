# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model text → :class:`ProposedIntent`, or a decline when the text is not one."""

from __future__ import annotations

import json
import re

from pydantic import ValidationError

from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.llm.intent import ProposedIntent

_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


def parse_intent(text: str) -> ProposedIntent | MatchDecline:
    """The intent in ``text`` (bare JSON or one fenced block); malformed output declines, never raises."""
    fenced = _FENCE.search(text)
    raw = fenced.group(1) if fenced else text.strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        return MatchDecline("model reply has no JSON object")
    try:
        return ProposedIntent.model_validate(json.loads(raw[start : end + 1]))
    except (json.JSONDecodeError, ValidationError) as exc:
        return MatchDecline(f"model reply is not an intent: {type(exc).__name__}")

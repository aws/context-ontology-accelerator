# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model text → :class:`ProposedIntent`, or a decline when the text is not one."""

from __future__ import annotations

import json
import re

from pydantic import ValidationError

from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.llm.intent import ProposedIntent, ProposedReadings

_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


def parse_intent(text: str) -> ProposedIntent | MatchDecline:
    """The intent in ``text`` (bare JSON or one fenced block); malformed output declines, never raises."""
    return _parse(text, ProposedIntent, "an intent")


def parse_readings(text: str) -> ProposedReadings | MatchDecline:
    """The readings in ``text``, for a several-entity catalog; malformed output declines, never raises."""
    return _parse(text, ProposedReadings, "a set of readings")


def _parse[T: (ProposedIntent, ProposedReadings)](text: str, model: type[T], what: str) -> T | MatchDecline:
    fenced = _FENCE.search(text)
    raw = fenced.group(1) if fenced else text.strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        return MatchDecline("model reply has no JSON object")
    try:
        return model.model_validate(json.loads(raw[start : end + 1]))
    except json.JSONDecodeError as exc:
        return MatchDecline(f"model reply is not {what}: {type(exc).__name__}")
    except ValidationError as exc:
        # The keys that failed (never the values: they are the user's words), so a bad reply can be told apart.
        keys = sorted({".".join(str(p) for p in e["loc"][:2]) for e in exc.errors()})[:4]
        return MatchDecline(f"model reply is not {what}: {type(exc).__name__} ({', '.join(keys)})")

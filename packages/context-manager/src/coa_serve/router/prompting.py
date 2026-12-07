# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Prompt helpers shared by the router's model calls (the intent classifier, the task planner and composer).

Untrusted text in a prompt is datamarked: its words are joined by a per-request
token the system prompt explains, so the model reads it as data, not
instructions. A caller removes the token from the reply, so text the model
copies from the prompt reads normally. The classifier's and planner's replies
are JSON objects, read with :func:`first_json_object`; the task composer's reply
is prose, whose citation tags its caller checks.
"""

from __future__ import annotations

import json
import secrets


def new_marker() -> str:
    """A per-request datamarking token that cannot merge with a word, e.g. ``^3fa9^``."""
    return f"^{secrets.token_hex(2)}^"


def datamark(text: str, marker: str) -> str:
    """Interleave a random marker between words so the model reads the text as data, not instructions."""
    return marker.join(text.split())


def datamark_lines(text: str, marker: str) -> str:
    """:func:`datamark` each non-blank line, keeping the line breaks (a table keeps one line per row)."""
    return "\n".join(datamark(line, marker) for line in text.splitlines() if line.strip())


def first_json_object(text: str) -> dict:
    """The first JSON object in a model reply, ignoring prose around it and anything after it."""
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index >= 0:
        try:
            value, _ = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(value, dict):
                return value
        index = text.find("{", index + 1)
    raise ValueError("the model reply has no JSON object")

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Citation tags and row limits shared by every answer composer.

The synthesizer (LLM-written answers) and the router's ``join_parts`` (compound
answers, no LLM) write the same ``[^sql:n]`` / ``[^doc:n]`` tags and show rows
under the same cap, so both read them from here.
"""

from __future__ import annotations

import os
import re
from typing import TypeGuard

# The ``[^sql:n]`` and ``[^doc:n]`` tags this module's composers write and the API returns.
CITATION_TAG_RE = re.compile(r"\[\^(sql|doc):(\d+)\]")
# Any citation-shaped tag, including kinds this module's composers do not render
# (``[^sub:1]``, which only the task composer writes).
ANY_CITATION_TAG_RE = re.compile(r"\[\^[a-z]+:\d+\]")
SQL_SOURCE_ID_RE = re.compile(r"sql:\d+")

# Longest cell value shown for a row.
MAX_CELL_LENGTH = 200
# Rows shown per answer by default; TIER3_SYNTH_MAX_ROWS raises it per deployment.
MAX_STRUCTURED_ROWS = 20


def valid_sql_source_id(source: object) -> TypeGuard[str]:
    """Whether ``source`` is a well-formed query id (``sql:n``) that a row can be cited by."""
    return isinstance(source, str) and SQL_SOURCE_ID_RE.fullmatch(source) is not None


def defang(text: str) -> str:
    """Break any ``[^`` in untrusted or row text so it can never read as a citation tag."""
    return text.replace("[^", "[ ^")


def max_structured_rows() -> int:
    """Structured-row budget for an answer (default 20, env-tunable).

    A fixed 20-row cap can cut a wide result (7 days x 14 countries = 98 rows)
    so the model reports retrieved data as missing; ``TIER3_SYNTH_MAX_ROWS``
    raises it, clamped to 1..2000 (about 400 KB of prompt at worst).
    """
    try:
        v = int(os.environ.get("TIER3_SYNTH_MAX_ROWS", str(MAX_STRUCTURED_ROWS)))
    except ValueError:
        v = MAX_STRUCTURED_ROWS
    return max(1, min(2000, v))

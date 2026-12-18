# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The matcher's own notion of "the same word", given to the write-time ambiguity checks.

``coa_common.governed_model.ambiguity`` compares phrases a question can say; whether two words are one word up to
inflection (``bought``/``buy``, ``orders``/``order``) is the Tier 1 lexicon's to say, so this service registers it.
A lexicon that cannot load leaves words comparing by spelling (the check is then only as strict as spelling, so
``viewer``/``viewers`` pass as two phrases); that is logged as an error, once per distinct failure, not per word.
"""

from __future__ import annotations

import functools

import structlog
from coa_common.governed_model import ambiguity

logger = structlog.get_logger(__name__)


@functools.cache
def _report_lexicon_unavailable(error: str, detail: str) -> None:
    """Log that words compare by spelling only, once per distinct failure (its exception class and message)."""
    logger.error("term_matching_lexicon_unavailable", error=error, detail=detail)


def same_word(a: str, b: str) -> bool:
    """Whether ``a`` and ``b`` are one word to the matcher, or just spelled alike when its lexicon is unavailable."""
    if a == b:
        return True
    try:
        from coa_serve.tier1 import lexicon  # noqa: PLC0415  (the metric routes import without the evaluate stack)

        return bool(lexicon.same_word(a, b))
    except Exception as exc:  # no model for the language: spelling decides, and the write still goes through
        _report_lexicon_unavailable(type(exc).__name__, str(exc))
        return False


ambiguity.use_word_matcher(same_word)

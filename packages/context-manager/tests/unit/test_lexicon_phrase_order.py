# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every phrase list of the lexicon is read longest first, in a fixed order: where two entries overlap ("leaving" and
"leaving out"), the longer one is the match, whatever the process's hash seed."""

from __future__ import annotations

import pytest
from coa_serve.tier1 import lexicon

pytestmark = pytest.mark.unit

_PHRASE_LISTS = (
    "count_phrases",
    "denial_emphasis",
    "negating_words",
    "unread_wording",
)


@pytest.mark.parametrize("field", _PHRASE_LISTS)
def test_a_phrase_list_is_longest_first_in_a_fixed_order(field: str) -> None:
    with lexicon.using("en"):
        phrases = getattr(lexicon.active(), field)
    assert list(phrases) == sorted(set(phrases), key=lambda p: (-len(p), p))

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A refusal message is the rule a validator named, then what the public code means; internal detail stays back."""

from __future__ import annotations

import pytest
from coa_common.refusal_registry import REGISTRY, public_code, refusal_meaning, refusal_message

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("code", sorted(REGISTRY))
def test_every_registered_code_has_a_meaning(code: str) -> None:
    assert len(refusal_meaning(code)) > 20


def test_an_unregistered_code_still_says_something() -> None:
    assert "never_registered" in refusal_meaning("never_registered")


def test_the_rule_comes_first_and_the_meaning_follows() -> None:
    message = refusal_message("unknown_metric", "no segment 'nope'.")
    assert message.startswith("no segment 'nope'. ") and refusal_meaning("unknown_metric") in message


def test_without_a_rule_the_message_is_the_meaning() -> None:
    assert refusal_message("unsupported_composition") == refusal_meaning("unsupported_composition")


def test_an_internal_code_keeps_its_detail_back() -> None:
    assert public_code("bad_definition") == "internal_refusal"
    message = refusal_message("bad_definition", "stored definition 'x' names table t")
    assert "table t" not in message and message == refusal_meaning("internal_refusal")


def test_the_new_term_codes_are_public_and_defined() -> None:
    for code in ("ambiguous_term", "duplicate_definition"):
        assert public_code(code) == code and REGISTRY[code]["level"] == "definition"

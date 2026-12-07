# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A refused document field says which rule it broke, in plain English.

``_shape.text`` and its identifier, qualified-name and IRI forms used to say "must be a valid non-empty string" for
every failure, so a class typed as ``Household`` read as if it were empty. The rule text lives here, beside the rule
(shared validation); the console only labels the field.
"""

from __future__ import annotations

import re

import pytest
from coa_common.governed_model import _shape, refusals

pytestmark = pytest.mark.unit


def _refusal(check, value) -> str:
    with pytest.raises(refusals.ModelError) as caught:
        check(value)
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    return caught.value.message


@pytest.mark.parametrize("value", ["", None])
@pytest.mark.parametrize("check", [_shape.text, _shape.ident, _shape.qualified, _shape.iri])
def test_an_empty_or_missing_field_is_required(check, value) -> None:
    assert _refusal(lambda v: check(v, "segment.name"), value) == "segment.name is required"


def test_a_field_that_is_not_text_says_so() -> None:
    assert _refusal(lambda v: _shape.text(v, "segment.name"), 5) == "segment.name must be text (got 5)"


def test_a_name_with_a_space_names_the_identifier_rule() -> None:
    assert _refusal(lambda v: _shape.ident(v, "segment.name"), "streamflix fan") == (
        "segment.name must be a name of letters, digits and _, starting with a letter or _ (got 'streamflix fan')"
    )


def test_a_qualified_name_names_its_rule() -> None:
    assert _refusal(lambda v: _shape.qualified(v, "dataset.source.table"), "a.b.c") == (
        "dataset.source.table must be a name of letters, digits and _, starting with a letter or _, optionally"
        " qualified once as schema.table (got 'a.b.c')"
    )


def test_a_class_that_is_not_an_iri_names_the_iri_rule() -> None:
    assert _refusal(lambda v: _shape.iri(v, "dataset.source.graphClass"), "Household") == (
        "dataset.source.graphClass must be a full IRI such as https://example.test/schema/Household (got 'Household')"
    )


def test_another_pattern_says_the_value_is_not_in_its_form() -> None:
    message = _refusal(lambda v: _shape.text(v, "sla.freshness", re.compile(r"^P")), "soon")
    assert message == "sla.freshness is not in the expected form (got 'soon')"


def test_a_long_value_is_shortened_in_the_message() -> None:
    message = _refusal(lambda v: _shape.ident(v, "segment.name"), "x " * 200)
    assert message.endswith("…')") and len(message) < 200

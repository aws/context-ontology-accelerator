# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A per-request model override: any well-formed model id, or only the ALLOWED_OVERRIDE_MODELS when that is set.

Without ALLOWED_OVERRIDE_MODELS (the default) any well-formed id is accepted, as before serve had its own Bedrock role.
Setting it narrows the overrides to exactly its models. A refused or malformed override is a typed 400.
"""

from __future__ import annotations

import pytest
from coa_serve import model_validation
from coa_serve.exceptions import ServeError
from coa_serve.model_validation import validate_model_id

pytestmark = pytest.mark.unit

QUERY_MODEL = "us.anthropic.claude-sonnet-5"
OTHER_MODEL = "us.anthropic.claude-haiku-4-5"


@pytest.fixture(autouse=True)
def _no_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_validation, "_ALLOWED_OVERRIDE_MODELS", None)
    monkeypatch.setenv("BEDROCK_MODEL_ID", QUERY_MODEL)


def test_without_an_allowlist_any_well_formed_model_is_a_valid_override() -> None:
    validate_model_id(QUERY_MODEL)
    validate_model_id(OTHER_MODEL)


def test_an_allowlist_permits_exactly_its_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_validation, "_ALLOWED_OVERRIDE_MODELS", {OTHER_MODEL})
    validate_model_id(OTHER_MODEL)
    with pytest.raises(ServeError) as refused:
        validate_model_id("us.amazon.nova-pro-v1:0")
    assert refused.value.status_code == 400
    assert isinstance(refused.value, ValueError)  # callers that catch ValueError keep working


def test_a_malformed_override_is_a_400_too() -> None:
    with pytest.raises(ServeError) as refused:
        validate_model_id("model with spaces")
    assert refused.value.status_code == 400


def test_with_neither_setting_any_well_formed_model_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BEDROCK_MODEL_ID")
    validate_model_id(OTHER_MODEL)

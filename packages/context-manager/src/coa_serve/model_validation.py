# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-request model ID validation for LLM override."""

from __future__ import annotations

import os
import re

from .exceptions import ServeError

_MODEL_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._:/-]+$")

_ALLOWED_OVERRIDE_MODELS: set[str] | None = None
_raw_allowed = os.environ.get("ALLOWED_OVERRIDE_MODELS", "").strip()
if _raw_allowed:
    _ALLOWED_OVERRIDE_MODELS = {m.strip() for m in _raw_allowed.split(",") if m.strip()}


class ModelOverrideRefusedError(ServeError, ValueError):
    """A model override that is malformed or not invocable by serve: HTTP 400."""

    status_code = 400
    error_type = "ValidationError"


def _permitted_models() -> set[str] | None:
    """The permitted overrides: the ALLOWED_OVERRIDE_MODELS, or None (any well-formed id) when that is unset.

    Serve's Bedrock role may invoke exactly these: every model without an allowlist, only the allowlist with one.
    """
    return _ALLOWED_OVERRIDE_MODELS


def validate_model_id(model_id: str) -> None:
    """Validate a per-request model ID override.

    Raises ModelOverrideRefusedError (a ValueError) if the model ID fails the format check or is not permitted.
    """
    if not model_id or not isinstance(model_id, str):
        raise ModelOverrideRefusedError("modelId must be a non-empty string.")
    if len(model_id) > 256:
        raise ModelOverrideRefusedError(f"modelId too long ({len(model_id)} chars). Max 256.")
    if not _MODEL_ID_PATTERN.match(model_id):
        raise ModelOverrideRefusedError("modelId contains invalid characters.")
    permitted = _permitted_models()
    if permitted is not None and model_id not in permitted:
        raise ModelOverrideRefusedError(f"modelId {model_id!r} is not permitted for override.")

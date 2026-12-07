# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The refusal-code registry and the public error mapper's allowlist.

``refusal_codes.json`` lists every emitted code, its level, stage, meaning, status,
visibility and the profile version that introduced it. An internal code names the public
code it becomes; one that names none, or any code not registered, becomes ``internal_refusal``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REGISTRY_PATH = Path(__file__).with_name("refusal_codes.json")
REGISTRY: dict[str, dict[str, Any]] = {e["code"]: e for e in json.loads(REGISTRY_PATH.read_text())["codes"]}
UNMAPPED = "internal_refusal"
SERVED_PROFILE_VERSION = "0.1.0"
"""The profile this server serves: a profile-limit refusal names it, as the profile that imposed the limit."""


def public_code(code: str) -> str:
    """The code a public response carries for ``code``: itself when public, its mapping when internal."""
    entry = REGISTRY.get(code)
    if entry is None:
        return UNMAPPED
    if entry["visibility"] == "public":
        return code
    mapped = entry.get("publicCode")
    return str(mapped) if mapped else UNMAPPED

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parse JSON objects returned by the decomposition and reasoning planners."""

import json
from typing import Any


def parse_response_object(text: str) -> dict[str, Any] | None:
    """Read an object from a JSON reply or recover it from surrounding prose."""
    if not text:
        return None
    text = text.strip()
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        first, last = text.find("{"), text.rfind("}")
        if first < 0 or last <= first:
            return None
        try:
            value = json.loads(text[first : last + 1])
        except (ValueError, TypeError):
            return None
    return value if isinstance(value, dict) else None

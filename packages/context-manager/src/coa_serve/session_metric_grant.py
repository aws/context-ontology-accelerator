# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Apply current metric visibility to stored conversation answers."""

from __future__ import annotations

from typing import Any

_WITHHELD = "This earlier response is unavailable under your current metric permissions."


def readable_history(messages: list[dict[str, Any]], *, restricted: bool) -> list[dict[str, Any]]:
    """Withhold assistant turns when the current grant restricts metrics.

    Stored free text and result rows have no complete metric provenance, including legacy turns and answers produced
    under unrestricted access. Naming a permitted metric in that text does not prove the rest of the answer is safe.
    Keep caller-authored text, but never feed or replay an unattributed assistant answer under a restricted grant.
    """
    if not restricted:
        return messages
    return [
        {"role": "user", "content": message.get("content", "")}
        if message.get("role") == "user"
        else {"role": "assistant", "content": _WITHHELD}
        for message in messages
    ]

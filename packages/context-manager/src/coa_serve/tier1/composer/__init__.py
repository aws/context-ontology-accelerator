# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier-1 composers: ``ResolvedCall`` → governed query, one sub-package per mode (``sql``).

A new mode is a sub-package exposing a :class:`Composer`, registered in :func:`get_composer`.
"""

from __future__ import annotations

from coa_serve.tier1.composer.base import Composer, ComposeResult

MODES = ("sql",)
DEFAULT_MODE = "sql"


def get_composer(mode: str = DEFAULT_MODE) -> Composer:
    """The composer for ``mode``."""
    if mode == "sql":
        from coa_serve.tier1.composer.sql import SqlComposer

        return SqlComposer()
    raise ValueError(f"unknown composer mode {mode!r}; available: {', '.join(MODES)}")


__all__ = ["DEFAULT_MODE", "MODES", "ComposeResult", "Composer", "get_composer"]

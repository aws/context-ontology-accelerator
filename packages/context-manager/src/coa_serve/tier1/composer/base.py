# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The composer contract every mode implements: a ``ResolvedCall`` in, a governed query out.

A composer never reads the question, so any composer mode works with any matcher mode.
"""

from __future__ import annotations

from typing import Protocol

from coa_serve.tier1.metric_types import ComposeOk, ComposeRefusal, ResolvedCall

ComposeResult = ComposeOk | ComposeRefusal


class Composer(Protocol):
    """Renders a ``ResolvedCall`` into one query, or refuses with a typed reason."""

    def compose(self, call: ResolvedCall) -> ComposeResult:
        """The query for ``call`` (``ComposeOk.sql`` holds its text), or a ``ComposeRefusal``."""
        ...

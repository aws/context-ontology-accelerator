# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The matcher contract: a question in, a ``ResolvedCall`` or a decline out; never a rendered query."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from coa_serve.tier1.metric_types import ResolvedCall

if TYPE_CHECKING:
    from coa_serve.tier1.metric_types import MetricDefinition
    from coa_serve.tier1.values import ValueResolver


@dataclass(frozen=True)
class MatchDecline:
    """The matcher could not shape the question; the ``metrics`` it recognised go to Tier 2 as context."""

    reason: str
    # A refusal of the question's shape (OR, ranking …), not its wording: no other matcher mode retries it.
    final: bool = False
    metrics: tuple[str, ...] = ()


MatchResult = ResolvedCall | MatchDecline


class Matcher(Protocol):
    """Shapes a question into a ``ResolvedCall`` over one group of fragment metrics."""

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Shape ``question`` over one definition group; failures decline, never raise; CPU work runs off the loop."""
        ...

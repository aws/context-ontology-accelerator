# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the model proposes: a structured intent over the governed metrics, never a query.

These models are the boundary between untrusted model output and the matcher. They only
check shape; whether a metric, parameter, preset or value exists is the grounder's job.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Scalar = str | int | float | bool
PolarityName = Literal["include", "exclude"]
OpName = Literal["eq", "ne", "gt", "gte", "lt", "lte"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProposedFilter(_Strict):
    """A condition on a dimension: of the member ("in Georgia", "aged 25 to 34"), or of a fact's row."""

    dimension: str
    op: OpName = "eq"
    value: Scalar
    polarity: PolarityName = "include"
    # The question's own words for a number ("more than 5"): an ordering or a numeric dimension
    # binds only when that number is written there.
    quote: str | None = None


class ProposedNumber(_Strict):
    """A number the question states for a metric parameter, with its words and its comparison."""

    value: int | float
    quote: str  # the question's words, e.g. "a score over 0.9"
    comparator: OpName  # how the question compares: "over" is gt, "at least" is gte


class ProposedCondition(_Strict):
    """One governed metric the question asks about."""

    metric: str
    polarity: PolarityName = "include"
    preset: str | None = None  # one of the metric's declared presets ("heavy", "a lot of")
    # Values as the question names them; a number parameter takes a ProposedNumber.
    params: dict[str, ProposedNumber | Scalar] = Field(default_factory=dict)
    # The fact at all, whatever its value ("never logged a workout", "follows any coach"). Explicit,
    # so an omitted value the model could not name never silently widens to "any".
    any_value: bool = False
    # Details of THIS fact's own row ("yoga IN LONDON": the city of that workout). A member
    # filter on the same dimension means a member-level or any-row detail instead.
    filters: tuple[ProposedFilter, ...] = ()


class ProposedIntent(_Strict):
    """The model's reading of a question, or its reason for declining."""

    decline: str | None = None
    conditions: tuple[ProposedCondition, ...] = ()
    member_filters: tuple[ProposedFilter, ...] = ()
    read: Literal["members", "count"] = "members"
    group_by: str | None = None
    measure: str | None = None
    # Parts of the question no condition expresses ("last week", "the most", "maybe"): any
    # entry means the call would answer a different question, so the matcher declines.
    unmapped: tuple[str, ...] = ()

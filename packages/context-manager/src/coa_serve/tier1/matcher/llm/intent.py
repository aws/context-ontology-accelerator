# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the model proposes: a structured intent over the governed metrics, never a query.

These models are the boundary between untrusted model output and the matcher. They only
check shape; whether a metric, parameter, preset or value exists is the grounder's job.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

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
    # The noun phrase(s) the question counts or lists ("customers", "members and people"), copied from it: what the
    # route reads to tell which subject was asked for. None when the model gave no such key.
    subjects: tuple[str, ...] | None = None

    # The words that only ask for the answer ("show", "give me", "how many"), copied from the question: a catalog value
    # spelled like one of them ("Show", a genre) is not a second condition there.
    request_words: tuple[str, ...] = ()

    @field_validator("subjects", "request_words", mode="before")
    @classmethod
    def _one_subject_as_text(cls, value: object) -> object:
        """A model that gives one subject or request phrase as a bare string means it, not a malformed intent."""
        return (value,) if isinstance(value, str) else value


class ProposedReadings(_Strict):
    """The model's readings of one question against several entities: one reading per entity.

    ``entities`` is kept as the model wrote it and each reading is checked alone (``readings``): one malformed reading
    declines only its own entity. ``subjects`` and ``request_words`` are the question's, read once for every reading.
    ``decline`` is a reply that declined the whole question instead of reading it per entity.
    """

    # A stray top-level key the intent has no field for is dropped, and an ``entities`` item that is not an object reads
    # as no reading for any entity: neither declines every entity (each reading is checked alone in ``readings``). A
    # key that is an intent field (``read``, ``unmapped``, ``conditions``...) misplaced at the top level is kept, so the
    # reply still declines: dropping it would change what the question asks (a count read as a list, a leftover
    # phrase forgotten).
    @model_validator(mode="before")
    @classmethod
    def _drop_stray_keys(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        known = set(cls.model_fields) | set(ProposedIntent.model_fields)
        return {k: v for k, v in data.items() if k in known}

    entities: tuple[Any, ...] = ()
    subjects: tuple[str, ...] | None = None
    request_words: tuple[str, ...] = ()
    decline: str | None = None

    @field_validator("subjects", "request_words", mode="before")
    @classmethod
    def _one_subject_as_text(cls, value: object) -> object:
        """As ``ProposedIntent``: one phrase given as a bare string is meant as a list of one."""
        return (value,) if isinstance(value, str) else value

    def readings(self, names: Sequence[str]) -> dict[str, ProposedIntent | str]:
        """Each of ``names``' intent (carrying the question's subjects and request words), or why it has none.

        A reading names its entity as the catalog does; a name that differs only in case is that entity when exactly
        one entity is written that way. An entity read twice has no intent (the model contradicted itself), nor has
        one whose reading is malformed, nor one the reply leaves out.
        """
        folded: dict[str, list[str]] = {}
        for name in names:
            folded.setdefault(name.casefold(), []).append(name)

        def entity_of(said: object) -> str | None:
            if not isinstance(said, str):
                return None
            if said in names:
                return said
            same = folded.get(said.casefold(), [])
            return same[0] if len(same) == 1 else None

        found: dict[str, list[dict[str, Any]]] = {}
        for raw in self.entities:
            if not isinstance(raw, dict):
                continue
            name = entity_of(raw.get("entity"))
            if name is not None:
                found.setdefault(name, []).append(raw)
        out: dict[str, ProposedIntent | str] = {}
        for name in names:
            given = found.get(name, [])
            if self.decline is not None and not given:
                out[name] = self.decline
            elif not given:
                out[name] = "the model gave no reading for this entity"
            elif len(given) > 1:
                out[name] = "the model read the question two ways for this entity"
            else:
                out[name] = self._intent(given[0])
        return out

    def _intent(self, raw: dict[str, Any]) -> ProposedIntent | str:
        reading = {k: v for k, v in raw.items() if k not in ("entity", "subjects", "request_words")}
        try:
            return ProposedIntent.model_validate(
                reading | {"subjects": self.subjects, "request_words": self.request_words}
            )
        except ValidationError as exc:
            # The keys that failed (never the values: they are the user's words).
            keys = sorted({".".join(str(p) for p in e["loc"][:2]) for e in exc.errors()})[:4]
            return f"model reading is not an intent: {type(exc).__name__} ({', '.join(keys)})"

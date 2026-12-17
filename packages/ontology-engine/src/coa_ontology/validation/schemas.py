# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pydantic schemas and enums for ontology validation requests, findings, and reports."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, field_validator


class ValidationTier(StrEnum):
    """Validation tier: core checks (tier 1), scoring (tier 2), or review (tier 3).

    ``tier1_blocking`` keeps its earlier name: a tier-1 error blocks an ontology import that asks for the tier-1
    checks (``validate_tier1``), and the import's graph-source binding errors, of this tier too, block every import,
    with or without it. It never blocks a proposal's validation or acceptance.
    """

    tier1_blocking = "tier1_blocking"
    tier2_scoring = "tier2_scoring"
    tier3_review = "tier3_review"


# There are exactly three tiers, so a de-duplicated request can never list more
# than that. Repeating a tier used to re-run its validators once per occurrence:
# `tiers` repeated fifty times parsed and validated the ontology fifty
# times and, with OOPS_ENDPOINT set, made fifty external OoPS! calls. Requests
# are de-duplicated before this bound applies, so a caller that repeats a tier
# is served rather than rejected.
MAX_VALIDATION_TIERS = len(ValidationTier)


def dedupe_preserving_order[T](values: list[T], *, limit: int | None = None) -> list[T]:
    """Drop repeated entries while keeping the caller's ordering.

    Args:
        values: The submitted list.
        limit: Stop once more than this many distinct entries have been seen.
            The request validators pass their ``max_length`` here: this runs
            before type validation, on raw caller input, and the membership
            test is linear in the entries kept so far, so without a limit a
            body of tens of thousands of distinct junk strings costs quadratic
            time before ``max_length`` rejects it. Returning ``limit + 1``
            entries keeps that rejection intact.

    Returns:
        The list with later duplicates removed. Non-lists are returned untouched
        so Pydantic still reports the real type error.
    """
    if not isinstance(values, list):
        return values
    seen: list[T] = []
    for value in values:
        if value not in seen:
            seen.append(value)
            if limit is not None and len(seen) > limit:
                break
    return seen


class Severity(StrEnum):
    """Severity of a validation finding: error, warning (scored), or info (review).

    A proposal's validation has not passed while it has an error; accepting the proposal does not wait for it.
    """

    error = "error"  # tier 1
    warning = "warning"  # tier 2 — scored
    info = "info"  # tier 3 — flagged for review


class ValidationFinding(BaseModel):
    """A single validation result: its tier, severity, code, message, and subject."""

    validator: str  # which validator produced this
    tier: ValidationTier
    severity: Severity
    code: str  # machine-readable finding code
    message: str
    subject: str | None = None  # URI of the offending element
    details: dict | None = None


class ValidationRequest(BaseModel):
    """Request to validate an ontology.

    The namespace is bound from the request's ``?namespace=`` query param,
    not the body — keep it off this schema so a caller can't pass a
    different namespace than the one their token authorized.
    """

    ontology_id: str  # fetch from ontology-catalog by ID (URI)
    ontology_turtle: str | None = None  # optional: override with inline Turtle content
    tiers: Annotated[  # which tiers to run; de-duplicated, then capped
        list[ValidationTier], Field(max_length=MAX_VALIDATION_TIERS)
    ] = [
        ValidationTier.tier1_blocking,
        ValidationTier.tier2_scoring,
        ValidationTier.tier3_review,
    ]
    shacl_shapes_turtle: str | None = None  # optional custom SHACL shapes
    competency_questions: list[str] | None = None  # natural-language questions the ontology should answer

    @field_validator("tiers", mode="before")
    @classmethod
    def _dedupe_tiers(cls, value: list[ValidationTier]) -> list[ValidationTier]:
        """De-duplicate before ``max_length`` applies, so repeats are served, not rejected."""
        return dedupe_preserving_order(value, limit=MAX_VALIDATION_TIERS)


class StructuralMetrics(BaseModel):
    """OntoQA-style structural metrics (Tier 2)."""

    class_count: int = 0
    object_property_count: int = 0
    datatype_property_count: int = 0
    relationship_richness: float | None = None  # non-inheritance / total relations
    attribute_richness: float | None = None  # datatype props / classes
    inheritance_richness: float | None = None  # subclass relations / classes
    max_depth: int | None = None
    connected_components: int | None = None


class ValidationReport(BaseModel):
    """Aggregated result of a validation run: pass/fail, findings, metrics, and tiers run."""

    job_id: str
    ontology_id: str | None = None
    passed: bool  # True if no tier1 errors
    findings: list[ValidationFinding]
    metrics: StructuralMetrics | None = None
    tiers_run: list[ValidationTier]
    created_at: datetime


class JobStatus(StrEnum):
    """Lifecycle state of an asynchronous validation job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class JobResponse(BaseModel):
    """API response wrapping a validation job's status and, when done, its report."""

    job_id: str
    status: JobStatus
    created_at: datetime
    report: ValidationReport | None = None
    error: str | None = None

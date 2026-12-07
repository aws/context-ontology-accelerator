# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The hybrid plan's code-side verify engine (router ``PlanKind.HYBRID``).

A hybrid question filters structured rows (a make, a model, a state, a year, a
count) but narrows them by a condition stated only in report narrative. The
structured tier returns the candidate record ids and the answer columns; this
engine reads each candidate's report in full, runs one bounded probe per report
(a yes/no check of the narrative condition, and/or extraction of a named
attribute such as an operator or owner), then computes the answer over the
checked candidates in code — a count, a distinct list, or a group-by with a
threshold. It is fail-closed: a probe that errors or runs past the deadline
leaves its candidate ``unchecked`` and such a candidate is never counted or
listed.

The engine is pure orchestration behind the :class:`ReportProbe` seam, so it is
unit-testable with no Bedrock, OpenSearch or orchestrator. :mod:`.wiring` holds
the live seams: the question split, the SQL candidate source over the governed
Tier 2, and the report reader over the namespace's documents.
"""

from __future__ import annotations

from .engine import (
    AggregationKind,
    CandidateSource,
    HybridAnswer,
    HybridEngine,
    HybridQuery,
)
from .probe import (
    DEFAULT_MAX_REPORT_CHARS,
    DEFAULT_PROBE_TIMEOUT_S,
    ReportConditionProbe,
    ReportReader,
)
from .verify import (
    DEFAULT_CONCURRENCY,
    DEFAULT_MAX_CANDIDATES,
    Candidate,
    ProbeResult,
    ReportProbe,
    VerifyOutcome,
    count_groups_over,
    distinct_values,
    groups_over,
    verify_candidates,
)
from .wiring import (
    BedrockHybridSplitter,
    HybridPlanDeps,
    HybridSplit,
    IndexedReportReader,
    SqlCandidateSource,
    parse_split,
)

__all__ = [
    "DEFAULT_CONCURRENCY",
    "DEFAULT_MAX_CANDIDATES",
    "DEFAULT_MAX_REPORT_CHARS",
    "DEFAULT_PROBE_TIMEOUT_S",
    "AggregationKind",
    "BedrockHybridSplitter",
    "HybridPlanDeps",
    "HybridSplit",
    "IndexedReportReader",
    "SqlCandidateSource",
    "parse_split",
    "Candidate",
    "CandidateSource",
    "HybridAnswer",
    "HybridEngine",
    "HybridQuery",
    "ProbeResult",
    "ReportConditionProbe",
    "ReportProbe",
    "ReportReader",
    "VerifyOutcome",
    "count_groups_over",
    "distinct_values",
    "groups_over",
    "verify_candidates",
]

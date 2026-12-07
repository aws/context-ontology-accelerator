# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The hybrid verify engine: per-report checks of a structured candidate set, aggregated in code.

See :mod:`coa_serve.tier3.hybrid` for the plan this serves. This module is pure
orchestration: it schedules one :class:`ReportProbe` per candidate under a
concurrency limit and the request deadline, collects the results fail-closed, and
offers code-side aggregators (count, distinct list, group-by with a threshold)
over the candidates whose report confirmed the condition.

Fail-closed rule (security- and correctness-critical): a probe that raises, times
out, or does not finish before the deadline yields ``matched=None`` — the
candidate is ``unchecked``. An unchecked candidate is never counted as a match and
never contributes a value to a list or a group. The engine reports how many were
unchecked and whether the candidate set was capped or the deadline was hit, so a
caller can state that an answer is a lower bound rather than silently under-count.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

import structlog

from ...deadline import Deadline

logger = structlog.get_logger(__name__)

# A candidate cap keeps the fan-out bounded for a broad structured filter; a value
# the LLD tunes per deployment. The default is deliberately generous so a genuine
# exhaustive set (the NTSB narratives are one report per accident) is covered: a
# column filter such as "fatal accidents" can name a few hundred events.
DEFAULT_MAX_CANDIDATES = 300
# How many report probes run at once. Each probe is one bounded LLM call on the
# fast model, so this bounds the concurrent Bedrock load the hybrid plan adds;
# 16 at a time checks 300 reports in well under a minute.
DEFAULT_CONCURRENCY = 16


@dataclass(frozen=True)
class Candidate:
    """One structured-query candidate: the id used to fetch its report and the answer columns SQL returned.

    ``record_id`` is the document/record key the knowledge tier reads the report
    by (for example an NTSB event id). ``fields`` are the answer columns the
    structured tier already returned for this record (``{"state": "CA",
    "make": "CESSNA"}``); an aggregator reads a value from here or, when the
    attribute lives only in the narrative, from the probe's extracted fields.
    """

    record_id: str
    fields: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProbeResult:
    """One report probe's outcome.

    ``matched`` is ``True`` when the report confirms the narrative condition,
    ``False`` when it refutes it, and ``None`` when the probe could not reach a
    verdict (an error, a guardrail block, or the deadline) — the fail-closed
    "unchecked" state, which is never counted as a match. ``fields`` carries any
    attribute the probe extracted from the full report (for example an operator or
    owner name) for a list that needs a named attribute. ``citation`` is the report
    id or name to cite for this candidate.
    """

    record_id: str
    matched: bool | None
    fields: Mapping[str, str] = field(default_factory=dict)
    citation: str | None = None


class ReportProbe(Protocol):
    """Reads one candidate's report in full and returns a bounded verdict.

    The implementation (the LLD follow-up) reads the report by ``candidate.record_id``
    through the knowledge tier, runs one bounded yes/no LLM check of the narrative
    condition and/or extracts the named attribute, and screens the input with the
    retrieval guardrail exactly like other synthesis inputs, through the dedicated
    Bedrock role client. It MUST NOT raise: any error is returned as
    ``ProbeResult(record_id, None)`` so the engine fails closed. The engine also
    guards against a raising probe, but a probe that fails closed itself gives a
    clearer reason.
    """

    async def check(self, candidate: Candidate) -> ProbeResult:
        """Return the verdict for ``candidate`` (``matched=None`` when undecidable)."""
        ...


@dataclass(frozen=True)
class VerifyOutcome:
    """The result of verifying a candidate set: every candidate's probe result, with run metadata.

    ``results`` has one entry per verified candidate, in candidate order.
    ``total`` is the candidate count before the cap. ``capped`` is true when more
    candidates were returned than the cap allowed (the extra ones were not
    verified). ``deadline_hit`` is true when the deadline stopped verification
    before every scheduled probe finished (the unfinished ones are unchecked).
    """

    results: tuple[ProbeResult, ...] = ()
    total: int = 0
    capped: bool = False
    deadline_hit: bool = False

    @property
    def matched(self) -> tuple[ProbeResult, ...]:
        """The candidates whose report confirmed the condition (``matched is True``)."""
        return tuple(r for r in self.results if r.matched is True)

    @property
    def unchecked(self) -> tuple[ProbeResult, ...]:
        """The candidates with no verdict (``matched is None``): never counted or listed."""
        return tuple(r for r in self.results if r.matched is None)

    @property
    def match_count(self) -> int:
        """How many candidates confirmed the condition. A lower bound when any are unchecked."""
        return len(self.matched)

    @property
    def complete(self) -> bool:
        """Whether every candidate reached a verdict and none were dropped by the cap or deadline."""
        return not self.unchecked and not self.capped and not self.deadline_hit


async def verify_candidates(
    candidates: Sequence[Candidate],
    probe: ReportProbe,
    *,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    concurrency: int = DEFAULT_CONCURRENCY,
    deadline: Deadline | None = None,
) -> VerifyOutcome:
    """Verify each candidate's report with ``probe``, bounded by the cap, concurrency and deadline.

    Caps the candidate set at ``max_candidates`` (the rest are left unverified and
    ``capped`` is set). Runs the probes with at most ``concurrency`` in flight. When
    a ``deadline`` is given, no probe is started once it has expired and the whole
    run is abandoned when the deadline passes while probes are still in flight;
    either way the unverified candidates are reported as unchecked (``matched=None``),
    never as non-matches. Never raises for a probe failure: a probe that raises is
    caught and its candidate is unchecked.
    """
    cap = max(1, int(max_candidates))
    selected = list(candidates[:cap])
    capped = len(candidates) > cap
    if not selected:
        return VerifyOutcome(results=(), total=len(candidates), capped=capped)

    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[int, ProbeResult] = {}

    async def run(index: int, candidate: Candidate) -> None:
        async with semaphore:
            if deadline is not None and deadline.expired():
                return  # left unchecked below
            try:
                result = await probe.check(candidate)
            except Exception as exc:  # noqa: BLE001 — fail closed: a probe error leaves the candidate unchecked
                logger.warning(
                    "hybrid_probe_failed",
                    record_id=candidate.record_id,
                    error_type=type(exc).__name__,
                )
                return
            results[index] = result

    tasks = [asyncio.create_task(run(i, c)) for i, c in enumerate(selected)]
    deadline_hit = False
    try:
        if deadline is not None:
            async with asyncio.timeout(deadline.remaining_s()):
                await asyncio.gather(*tasks)
        else:
            await asyncio.gather(*tasks)
    except TimeoutError:
        deadline_hit = True
        for task in tasks:
            task.cancel()
        # Await the cancellations so no probe keeps running past the deadline.
        await asyncio.gather(*tasks, return_exceptions=True)

    ordered = tuple(
        results.get(i, ProbeResult(record_id=c.record_id, matched=None, citation=c.record_id))
        for i, c in enumerate(selected)
    )
    return VerifyOutcome(results=ordered, total=len(candidates), capped=capped, deadline_hit=deadline_hit)


def _value(result: ProbeResult, field_name: str, candidate_fields: Mapping[str, Mapping[str, str]]) -> str | None:
    """A matched candidate's value for ``field_name``: the probe's extracted field first, then the SQL column.

    The probe's own extraction wins because a named attribute (an operator, an
    owner) that lives only in the narrative is filled in by the probe; a structured
    column (a state, a make) is carried on the candidate and passed in via
    ``candidate_fields``. An empty or missing value yields ``None``.
    """
    value = result.fields.get(field_name)
    if not value:
        value = (candidate_fields.get(result.record_id, {}) or {}).get(field_name)
    return value or None


def distinct_values(
    outcome: VerifyOutcome,
    field_name: str,
    *,
    candidate_fields: Mapping[str, Mapping[str, str]] | None = None,
) -> list[str]:
    """The distinct values of ``field_name`` over the matched candidates, deduped case-insensitively.

    Only matched (confirmed) candidates contribute. A value is read from the
    probe's extracted fields first, then from the structured columns in
    ``candidate_fields``. Values are deduped by casefold, keeping the first
    spelling seen, and returned in sorted order so the answer is stable run to run.
    Unchecked candidates never appear.
    """
    candidate_fields = candidate_fields or {}
    seen: dict[str, str] = {}
    for result in outcome.matched:
        value = _value(result, field_name, candidate_fields)
        if value is None:
            continue
        key = value.casefold()
        if key not in seen:
            seen[key] = value
    return sorted(seen.values(), key=str.casefold)


def groups_over(
    outcome: VerifyOutcome,
    field_name: str,
    threshold: int,
    *,
    candidate_fields: Mapping[str, Mapping[str, str]] | None = None,
) -> list[tuple[str, int]]:
    """Groups of matched candidates by ``field_name`` whose count is strictly greater than ``threshold``.

    Counts only matched candidates, grouped by the value of ``field_name`` (read
    as in :func:`distinct_values`), and keeps groups with ``count > threshold``
    (strictly greater — "more than N"). Returned highest count first, then by value
    for a stable order. Unchecked candidates never contribute to any group.
    """
    candidate_fields = candidate_fields or {}
    counts: Counter[str] = Counter()
    display: dict[str, str] = {}
    for result in outcome.matched:
        value = _value(result, field_name, candidate_fields)
        if value is None:
            continue
        key = value.casefold()
        counts[key] += 1
        display.setdefault(key, value)
    kept = [(display[k], n) for k, n in counts.items() if n > threshold]
    return sorted(kept, key=lambda item: (-item[1], item[0].casefold()))


def count_groups_over(
    outcome: VerifyOutcome,
    field_name: str,
    threshold: int,
    *,
    candidate_fields: Mapping[str, Mapping[str, str]] | None = None,
) -> int:
    """How many groups of matched candidates by ``field_name`` exceed ``threshold`` (a "how many ..." answer)."""
    return len(groups_over(outcome, field_name, threshold, candidate_fields=candidate_fields))

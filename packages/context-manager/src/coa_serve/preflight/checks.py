# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deterministic preflight: request checks and per-tier gates that make no LLM call.

``SystemPreflight`` rejects a request that no tier should run for: an empty or
unreadable question, an invalid pin option, or a namespace that does not exist.
The per-tier gates decide, before any tier runs, whether a tier can answer:

* ``RUN``     — there is positive evidence the tier can answer.
* ``SKIP``    — a check proved the tier cannot answer; it must not run.
* ``ABSTAIN`` — undetermined (missing signal or a failed check); run the tier.

Every check fails open: an error is logged and returns ``ABSTAIN`` (or, for the
system gate, lets the request through), so a broken check never blocks a
question that a tier could have answered.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import structlog

from ..mode import ACCEPTED_REQUEST_MODES
from ..tier2.skip.evaluator import Tier2SkipDecision
from .gibberish import looks_like_gibberish

if TYPE_CHECKING:
    from ..clients.sources_registry import SourceComposition, SourcesRegistry
    from ..tier1.metric_resolver import MetricResolver
    from ..tier2.skip.evaluator import Tier2SkipEvaluator
    from ..trace import TraceCollector

logger = structlog.get_logger(__name__)

_PIN_TIERS = frozenset({1, 2, 3})


class RejectionCode(StrEnum):
    """Why the deterministic system checks rejected a request before any tier ran.

    These are serve-side reason codes, a broader set than the API's
    ``RejectionCode`` (which carries only ``GIBBERISH``). At the wiring boundary
    each maps to the response the client sees:

    * ``GIBBERISH`` -> ``QueryRejectedError`` (400), ``RejectionCode.GIBBERISH``.
    * ``UNKNOWN_NAMESPACE`` -> ``NamespaceNotFoundError`` (404).
    * ``EMPTY_QUERY`` / ``INVALID_OPTION`` -> ``ValidationError`` (400).

    ``EMPTY_QUERY`` and ``INVALID_OPTION`` stay here as defense in depth: the
    direct (non-data-layer) request path does not range-check the tier pins, so
    this gate is their only guard there. They surface to the client as a
    ``ValidationError``, not as a wire ``RejectionCode``.
    """

    EMPTY_QUERY = "EMPTY_QUERY"
    GIBBERISH = "GIBBERISH"
    INVALID_OPTION = "INVALID_OPTION"
    UNKNOWN_NAMESPACE = "UNKNOWN_NAMESPACE"


class TierDecision(StrEnum):
    """A per-tier gate's verdict. Only ``SKIP`` stops a tier from running."""

    RUN = "run"
    SKIP = "skip"
    ABSTAIN = "abstain"


# Only an explicit SKIP or RUN from the Tier 2 evaluator maps through; anything else abstains.
_TIER2_DECISIONS: dict[Tier2SkipDecision, TierDecision] = {
    Tier2SkipDecision.SKIP: TierDecision.SKIP,
    Tier2SkipDecision.RUN: TierDecision.RUN,
}


@dataclass(frozen=True)
class SystemVerdict:
    """The system gate's result: either let the request through or reject it with a code."""

    rejected: bool = False
    code: RejectionCode | None = None
    message: str = ""

    @classmethod
    def accept(cls) -> SystemVerdict:
        """Let the request through."""
        return cls()

    @classmethod
    def reject(cls, code: RejectionCode, message: str) -> SystemVerdict:
        """Reject the request with ``code`` and a message safe to return to the caller."""
        return cls(rejected=True, code=code, message=message)


def invalid_pin(options: Mapping[str, Any]) -> str | None:
    """Return the name of the first invalid pin option, or ``None`` when every pin is valid."""
    for name in ("tierOverride", "startTier"):
        value = options.get(name)
        if value is None:
            continue
        # ``bool`` subclasses ``int``; ``True`` must not pass as tier 1.
        if isinstance(value, bool) or not isinstance(value, int) or value not in _PIN_TIERS:
            return name
    mode = options.get("mode")
    # The type check comes first: an unhashable value (a list or object) would
    # otherwise raise TypeError from the membership test.
    if mode is not None and (not isinstance(mode, str) or mode not in ACCEPTED_REQUEST_MODES):
        return "mode"
    return None


def _rejected(code: RejectionCode, message: str, namespace: str) -> SystemVerdict:
    """Log a rejection and return it. The question text is not logged; it is customer data."""
    logger.info("preflight_rejected", rejection_code=code.value, namespace=namespace)
    return SystemVerdict.reject(code, message)


class SystemPreflight:
    """Request checks run once per request, before routing. Never raises."""

    def __init__(self, sources_registry: SourcesRegistry | None = None) -> None:
        """Use ``sources_registry`` for the namespace check; ``None`` skips that check."""
        self._sources_registry = sources_registry

    async def check_request(
        self,
        query: str,
        namespace: str,
        options: Mapping[str, Any] | None = None,
        known_terms: Iterable[str] = (),
        language: str | None = None,
    ) -> SystemVerdict:
        """Return whether the request is rejected, and why.

        Cheap checks run first; the namespace lookup (the only I/O) runs last.

        Args:
            query: The question as received.
            namespace: The target namespace name or ID.
            options: The request options (pins are read from here).
            known_terms: Namespace metric names, synonyms and concept labels; a
                question mentioning one is never rejected as gibberish.
            language: The namespace language tag; the gibberish word-shape check
                runs only when it is English (see :func:`looks_like_gibberish`).
        """
        text = (query or "").strip()
        if not text:
            return _rejected(RejectionCode.EMPTY_QUERY, "The question is empty.", namespace)

        bad_pin = invalid_pin(options or {})
        if bad_pin is not None:
            return _rejected(RejectionCode.INVALID_OPTION, f"Invalid {bad_pin}.", namespace)

        try:
            if looks_like_gibberish(text, known_terms, language):
                return _rejected(RejectionCode.GIBBERISH, "The question is not readable text.", namespace)
        except Exception:  # noqa: BLE001 — fail open: a broken heuristic must not block a question
            logger.warning("preflight_gibberish_check_failed", exc_info=True)

        if self._sources_registry is not None:
            try:
                exists = await self._sources_registry.namespace_exists(namespace)
            except Exception:  # noqa: BLE001 — fail open: an unknown answer lets the request through
                logger.warning("preflight_namespace_check_failed", namespace=namespace, exc_info=True)
                exists = None
            # Only a definite "no" rejects; ``None`` means the lookup could not decide.
            # This check fails open on purpose: the serve entrypoint's own existence
            # check (which fails closed when the namespaces table is configured)
            # still runs before any request reaches preflight, so it stays the
            # authority on access. Preflight only spares a doomed request its work.
            if exists is False:
                return _rejected(RejectionCode.UNKNOWN_NAMESPACE, "The namespace does not exist.", namespace)

        return SystemVerdict.accept()


def _structured_skip(composition: SourceComposition) -> bool:
    """Same rule as ``TierGating.from_composition`` for Tiers 1 and 2: no DATABASE source."""
    return not composition.unknown and not composition.has_structured_source


class Tier1Preflight:
    """Whether governed-metric resolution (Tier 1) can answer. Never raises."""

    def __init__(self, metric_resolver: MetricResolver | None) -> None:
        """Read the namespace's governed metrics from ``metric_resolver``."""
        self._metric_resolver = metric_resolver

    def decide(self, namespace: str, composition: SourceComposition) -> TierDecision:
        """SKIP with no DATABASE source, or when the namespace has no governed metrics.

        "No governed metrics" is read from the resolver's in-memory index, but an
        empty index is proof only when it is FRESH for the namespace. A stale
        cache ABSTAINs instead: ``MetricResolver.match`` re-reads Neptune when the
        namespace's cache is stale, so a metric created inside the lookup TTL (or
        after a failed refresh) could still be answered — SKIP there would lose it.

        This gate never decides authorization. An empty ``allowedMetrics`` is a
        deny-all grant the orchestrator's ``_enforce_allowed_metrics`` enforces,
        which runs only if Tier 1 runs; so this gate takes no ``allowed_metrics``
        and never SKIPs on the caller's grant, leaving the deny to fire.

        Args:
            namespace: The target namespace.
            composition: The namespace's source composition.
        """
        try:
            if _structured_skip(composition):
                return TierDecision.SKIP
            resolver = self._metric_resolver
            # An unloaded resolver has an empty index that says nothing about the namespace.
            if resolver is None or not resolver.loaded or composition.unknown:
                return TierDecision.ABSTAIN
            if not resolver.list_all(namespace):
                # Empty index: SKIP only when fresh; a stale cache abstains (match may still answer).
                return TierDecision.ABSTAIN if resolver.is_stale(namespace) else TierDecision.SKIP
            return TierDecision.RUN
        except Exception:  # noqa: BLE001 — fail open
            logger.warning("preflight_tier1_check_failed", namespace=namespace, exc_info=True)
            return TierDecision.ABSTAIN


class Tier2Preflight:
    """Whether structured querying (Tier 2) can answer. Never raises."""

    def __init__(self, skip_evaluator: Tier2SkipEvaluator | None) -> None:
        """Ask ``skip_evaluator`` whether the query's top classes are all unmapped."""
        self._skip_evaluator = skip_evaluator

    async def decide(
        self,
        query: str,
        namespace: str,
        composition: SourceComposition,
        embedding: list[float] | None,
        *,
        trace: TraceCollector,
    ) -> TierDecision:
        """SKIP with no DATABASE source, or when the query's top classes are all unmapped."""
        try:
            if _structured_skip(composition):
                return TierDecision.SKIP
            if self._skip_evaluator is None:
                return TierDecision.ABSTAIN
            decision = await self._skip_evaluator.should_skip_tier2(query, namespace, embedding, trace=trace)
            return _TIER2_DECISIONS.get(decision, TierDecision.ABSTAIN)
        except Exception:  # noqa: BLE001 — fail open
            logger.warning("preflight_tier2_check_failed", namespace=namespace, exc_info=True)
            return TierDecision.ABSTAIN


class Tier3Preflight:
    """Whether Tier 3 can run, and separately whether its vector-search sub-step can. Never raises.

    The two answers differ on purpose. Tier 3 as a whole always runs: graph
    traversal and synthesis work without a documents source. Only its vector
    search needs one (``TierGating.skip_tier3_vector_search``). So ``decide()``,
    the per-tier answer the router's ``reconcile()`` reads, never returns SKIP,
    and ``vector_search()`` carries the narrower sub-step decision.
    """

    def decide(self, composition: SourceComposition, namespace: str = "") -> TierDecision:
        """Whether Tier 3 can run: always (RUN), or ABSTAIN when the composition is unknown.

        Args:
            composition: The namespace's source composition.
            namespace: The target namespace, for the log line if the check fails.
        """
        try:
            return TierDecision.ABSTAIN if composition.unknown else TierDecision.RUN
        except Exception:  # noqa: BLE001 — fail open
            logger.warning("preflight_tier3_check_failed", namespace=namespace, exc_info=True)
            return TierDecision.ABSTAIN

    def vector_search(self, composition: SourceComposition, namespace: str = "") -> TierDecision:
        """SKIP Tier 3's vector-search sub-step when the namespace has no DOCUMENTS source.

        Args:
            composition: The namespace's source composition.
            namespace: The target namespace, for the log line if the check fails.
        """
        try:
            if composition.unknown:
                return TierDecision.ABSTAIN
            return TierDecision.RUN if composition.has_unstructured_source else TierDecision.SKIP
        except Exception:  # noqa: BLE001 — fail open
            logger.warning("preflight_tier3_check_failed", namespace=namespace, exc_info=True)
            return TierDecision.ABSTAIN

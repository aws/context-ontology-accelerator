# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pluggable runtime validation framework (follow-up).

The serve layer validates result rows against the namespace's published
knowledge at query time. Historically this meant exactly one thing — SHACL
property-VALUE *constraints* — hard-wired into the orchestrator. This module
generalizes that into a small **plugin registry** so additional validation
*kinds* can be added without touching the orchestrator or each other:

  * SHACL constraints  — ``RuntimeShaclValidator`` (pyshacl, ``advanced=False``)
  * SHACL-AF rules      — ``RuntimeShaclValidator`` (pyshacl, ``advanced=True``; ``sh:rule``/``sh:sparql``)

A new validation *kind* (e.g. a SWRL reasoner) drops in by writing one
``ValidationPlugin`` and registering it in ``build_shacl_validator``.

Design contract
---------------
* A ``ValidationPlugin`` has a stable ``name`` and a ``validate(...)`` method
  with the SAME signature as the original ``RuntimeShaclValidator.validate`` —
  so the ``CompositeValidator`` is a drop-in for the orchestrator's existing
  ``shacl_validator`` slot (zero orchestrator changes; the per-request blocking,
  bounded executor, timeout, EMF metrics and trace step all wrap the composite
  unchanged).
* Every plugin FAILS OPEN and NEVER raises out of ``validate`` — it returns a
  ``ValidationOutcome`` (warnings or a ``SkipReason``). A plugin crash degrades
  to that plugin contributing nothing, never a query 500.
* The ``CompositeValidator`` runs enabled plugins IN ORDER and MERGES their
  outcomes (see ``merge_outcomes``): warnings are concatenated (each plugin
  namespaces its ``shape`` id), and the merged skip reason is only set when
  EVERY plugin skipped (so "some plugin produced warnings" always wins over
  "another plugin had nothing to check").

Flexibility
-----------
Which plugins are active is decided at construction time from service config
(``build_composite_validator``), so an operator turns a kind on/off per
environment via env vars without a code change — and a brand-new kind is added
by writing one ``ValidationPlugin`` and registering it in the builder.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

import structlog

from coa_common.shacl.rule_identity import RuleRef, rule_sort_key
from coa_common.shacl.runtime_validator import (
    UNVERIFIED_SKIP_REASONS,
    ConformanceWarning,
    SkipReason,
    ValidationOutcome,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

logger = structlog.get_logger(__name__)


class ValidationPlugin(Protocol):
    """One kind of runtime result validation (constraints, rules, …).

    Implementations MUST fail open: ``validate`` returns a ``ValidationOutcome``
    and never raises. ``name`` is a short, stable identifier used to namespace
    the warning ``shape`` ids and for logging/metrics attribution.
    """

    @property
    def name(self) -> str:
        """Short stable plugin id (e.g. ``shacl_constraints``, ``shacl_rules``)."""
        ...

    def validate(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        namespace: str,
        ontology_version: str,
    ) -> ValidationOutcome:
        """Validate ``rows`` for this kind; return warnings or a skip reason."""
        ...

    def validate_graph(
        self,
        data_graph: Any,
        namespace: str,
        ontology_version: str,
    ) -> ValidationOutcome:
        """Validate a prebuilt RDF data graph (Tier-3 graph source) for this kind.

        Same fail-open contract as :meth:`validate`: returns a
        ``ValidationOutcome`` (warnings or a skip reason) and never raises.
        ``data_graph`` is an ``rdflib.Graph`` whose focus nodes are the typed
        A-Box instances' real IRIs.
        """
        ...

    def has_shapes(self, namespace: str, ontology_version: str) -> bool:
        """Cheap probe: does a non-empty shapes artifact exist for this (ns, ver)?

        Lets callers skip expensive data-graph construction (e.g. the Tier-3
        Neptune A-Box fetch) when there is nothing to validate. MUST fail open —
        a load error returns ``True`` so the caller proceeds and the real
        validate/validate_graph path records the honest skip.
        """
        ...


def merge_outcomes(outcomes: Sequence[tuple[str, ValidationOutcome]]) -> ValidationOutcome:
    """Merge per-plugin outcomes into one composite ``ValidationOutcome``.

    Rules:
      * Warnings from every plugin are concatenated. Each plugin's ``shape`` id
        is prefixed with ``<plugin_name>:`` so the origin kind is visible in the
        trace/UI and two plugins can't collide on shape identity.
      * The composite is ``skipped`` ONLY when EVERY plugin skipped — a single
        plugin that ran (even conformant, zero warnings) makes the composite a
        non-skipped ``success``. This prevents a "nothing to check here" skip
        from one kind masking real validation by another.
      * The reported ``skip_reason`` (when all skipped) is the reason shared by
        all plugins if unanimous, else ``PRUNED`` as a neutral "nothing
        actionable" umbrella (the individual reasons remain in each plugin's own
        log line).

    Args:
        outcomes: ``(plugin_name, outcome)`` pairs in plugin order.

    Returns:
        A single merged ``ValidationOutcome``.
    """
    if not outcomes:
        return ValidationOutcome.skip(SkipReason.NO_SHAPES)

    merged_warnings: list[ConformanceWarning] = []
    any_ran = False
    skip_reasons: set[SkipReason] = set()
    constraints_checked = 0
    rules_checked = 0
    rules_unprojected = 0
    shapes_evaluated = 0
    # A column is only "unvalidated" when NO plugin validated it, so the merged
    # set is the INTERSECTION across plugins that reported one — a union would
    # overstate the gap and under-claim coverage. Plugins that report
    # nothing (the rules plugin, which does not gate on columns) are ignored
    # rather than treated as "everything unvalidated".
    unvalidated_sets: list[set[str]] = []
    rules_evaluated: set[RuleRef] = set()
    rules_not_evaluated: set[RuleRef] = set()

    for name, outcome in outcomes:
        # Accumulate WHAT each plugin checked regardless of skip — a plugin that
        # skipped simply contributes 0s, and a plugin that ran contributes its
        # tallies so the merged trace reports the whole picture.
        constraints_checked += outcome.constraints_checked
        rules_checked += outcome.rules_checked
        rules_unprojected += outcome.rules_skipped_unprojected
        shapes_evaluated += outcome.shapes_evaluated
        if outcome.skip_reason is not None:
            # A plugin that ran can still carry a reason: it ran partly (one of
            # its shapes failed), which must survive the merge.
            skip_reasons.add(outcome.skip_reason)
        # A plugin that skipped still knows which rules its artifact holds and could not run on
        # this result, so it names them; another plugin that did run them removes them below.
        rules_not_evaluated.update(outcome.rules_not_evaluated)
        if outcome.skipped:
            continue
        any_ran = True
        rules_evaluated.update(outcome.rules_evaluated)
        if outcome.unvalidated_columns:
            unvalidated_sets.append(set(outcome.unvalidated_columns))
        for w in outcome.warnings:
            # Namespace the shape id by plugin so origin is unambiguous and two
            # plugins cannot collide on the same shape URI.
            prefixed = w.shape if w.shape.startswith(f"{name}:") else f"{name}:{w.shape}"
            merged_warnings.append(
                ConformanceWarning(
                    row=w.row,
                    shape=prefixed,
                    message=w.message,
                    component=w.component,
                    # Preserve the derived-value flag — rebuilding the
                    # warning without it would silently drop the derived/asserted
                    # distinction the rules plugin computed.
                    derived=w.derived,
                    # Preserve the graph-source focus IRI (Tier-3) — without this
                    # the merge would strip focusNode and the DQ panel would lose
                    # the entity identity the graph path exists to surface.
                    focus=w.focus,
                    # Preserve the rule behind the shape, for the same reason.
                    rule=w.rule,
                    rule_id=w.rule_id,
                )
            )

    if not any_ran:
        # Everyone skipped. Report the unanimous reason when there is one; else,
        # prefer a reason that leaves rows unverified (an error, or the row/work
        # cap) over the neutral PRUNED umbrella, so one plugin's cap or failure is
        # not reported as a benign "nothing to check" and blocking still
        # withholds. Falls back to PRUNED only when the mixed reasons are all
        # benign. (Each plugin's own reason still appears in its log line.)
        if len(skip_reasons) == 1:
            reason = next(iter(skip_reasons))
        else:
            # Deterministic severity order so the reported reason is stable.
            reason = next(
                (r for r in UNVERIFIED_SKIP_REASONS if r in skip_reasons),
                SkipReason.PRUNED,
            )
        return ValidationOutcome(
            skipped=True,
            skip_reason=reason,
            constraints_checked=constraints_checked,
            rules_checked=rules_checked,
            rules_skipped_unprojected=rules_unprojected,
            shapes_evaluated=shapes_evaluated,
        )

    merged_warnings.sort(key=lambda w: (w.row, w.shape))
    merged_unvalidated = sorted(set.intersection(*unvalidated_sets)) if unvalidated_sets else []
    # Partial: some plugin ran, but another could not, or stopped at the row or
    # work cap. Keep the completed plugins' warnings and carry the reason on a
    # NOT-skipped outcome, so the trace says partial and blocking mode can fail
    # closed instead of treating the unverified rules as passed.
    partial_error = next((r for r in UNVERIFIED_SKIP_REASONS if r in skip_reasons), None)
    return ValidationOutcome(
        skipped=False,
        skip_reason=partial_error,
        warnings=merged_warnings,
        constraints_checked=constraints_checked,
        rules_checked=rules_checked,
        rules_skipped_unprojected=rules_unprojected,
        shapes_evaluated=shapes_evaluated,
        unvalidated_columns=merged_unvalidated,
        rules_evaluated=sorted(rules_evaluated, key=rule_sort_key),
        # A rule one plugin could not run but another ran counts as run.
        rules_not_evaluated=sorted(rules_not_evaluated - rules_evaluated, key=rule_sort_key),
    )


class CompositeValidator:
    """Run a fixed, ordered set of ``ValidationPlugin`` s and merge their results.

    Drop-in for the orchestrator's ``shacl_validator`` slot: exposes the same
    ``validate(rows, columns, namespace, ontology_version)``
    signature and returns a single merged ``ValidationOutcome``. A plugin that
    raises is caught here (fail-open) and contributes a ``validator_error`` skip
    rather than breaking the whole composite.
    """

    def __init__(self, plugins: Sequence[ValidationPlugin]) -> None:
        """Store the ordered plugin list (already filtered to the enabled set)."""
        self._plugins = list(plugins)

    @property
    def plugin_names(self) -> list[str]:
        """Names of the active plugins, in execution order."""
        return [p.name for p in self._plugins]

    def has_shapes(self, namespace: str, ontology_version: str) -> bool:
        """True if ANY plugin has a non-empty shapes artifact for this (ns, ver).

        Fail-open: a plugin probe that raises is treated as "maybe has shapes"
        so the caller still runs the real (fail-open) validate path.
        """
        for plugin in self._plugins:
            probe = getattr(plugin, "has_shapes", None)
            if probe is None:
                return True  # unknown plugin kind — don't skip work on its behalf
            try:
                if probe(namespace, ontology_version):
                    return True
            except Exception as e:  # pragma: no cover - probe is itself fail-open
                logger.debug("validation_plugin_has_shapes_error", plugin=plugin.name, error=type(e).__name__)
                return True
        return False

    def validate(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        namespace: str,
        ontology_version: str,
        partial_sink: Callable[[str, ValidationOutcome], None] | None = None,
    ) -> ValidationOutcome:
        """Run each enabled plugin and return the merged outcome (fail-open).

        ``partial_sink`` (optional): called with ``(plugin_name, outcome)`` as
        soon as EACH plugin finishes, before the next one starts. It lets a caller
        that runs this method under a wall-clock timeout (the orchestrator) recover
        the results of plugins that DID finish when a later plugin is still running
        at the deadline — so already-computed constraint violations still block
        instead of being discarded with the whole composite. The sink must
        be cheap and thread-safe (the orchestrator runs validate() on a worker
        thread). Plugins run in a fixed order (constraints before rules), so the
        sink observes constraints first.
        """
        if not self._plugins:
            return ValidationOutcome.skip(SkipReason.NO_SHAPES)

        results: list[tuple[str, ValidationOutcome]] = []
        for plugin in self._plugins:
            try:
                outcome = plugin.validate(rows, columns, namespace, ontology_version)
            except Exception as e:  # a single plugin must never break the composite
                # Type only, never str(e): could echo a row literal (PII).
                logger.warning("validation_plugin_error", plugin=plugin.name, error=type(e).__name__)
                outcome = ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
            results.append((plugin.name, outcome))
            if partial_sink is not None:
                try:
                    partial_sink(plugin.name, outcome)
                except Exception as e:  # pragma: no cover - sink must never break validation
                    logger.debug("validation_partial_sink_error", plugin=plugin.name, error=type(e).__name__)

        return merge_outcomes(results)

    def validate_graph(
        self,
        data_graph: Any,
        namespace: str,
        ontology_version: str,
    ) -> ValidationOutcome:
        """Run each plugin's graph validation and return the merged outcome.

        Tier-3 (document/graph source) analogue of :meth:`validate`. Each plugin
        validates the SAME prebuilt data graph under its own shapes artifact
        (constraints vs SHACL-AF rules), and the per-plugin outcomes are merged
        exactly like the row path — so a request validated by BOTH the
        constraints and the rules plugin surfaces one combined DQ panel. Same
        fail-open contract: a plugin that raises contributes a ``validator_error``
        skip, never breaks the composite.
        """
        if not self._plugins:
            return ValidationOutcome.skip(SkipReason.NO_SHAPES)

        results: list[tuple[str, ValidationOutcome]] = []
        for plugin in self._plugins:
            try:
                outcome = plugin.validate_graph(data_graph, namespace, ontology_version)
            except Exception as e:  # a single plugin must never break the composite
                # Type only, never str(e): could echo a graph literal (PII).
                logger.warning("validation_plugin_graph_error", plugin=plugin.name, error=type(e).__name__)
                outcome = ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
            results.append((plugin.name, outcome))

        return merge_outcomes(results)

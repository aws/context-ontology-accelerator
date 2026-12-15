# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed vocabulary one question may use: a group's metrics and their member space."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from coa_serve.tier1.matcher.llm.reading import relevance
from coa_serve.tier1.matcher.shared_terms import definition_terms
from coa_serve.tier1.metric_types import FragmentMetric, MemberSpace, MetricDefinition, ParamType
from coa_serve.tier1.values import ValueCatalog, ValueResolver

_RANKED_MAX = 20_000  # stored values ranked per class for the sample (a bound on a huge class)


@dataclass(frozen=True)
class CatalogMetric:
    """A fragment metric with the author's words for it."""

    fragment: FragmentMetric
    description: str = ""
    synonyms: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()  # the author's declared predicates; a legacy fragment's are its synonyms


@dataclass(frozen=True)
class MetricCatalog:
    """The metrics of one group (one member space, one data source)."""

    space: MemberSpace
    metrics: dict[str, CatalogMetric]

    @classmethod
    def from_definitions(cls, definitions: Sequence[MetricDefinition]) -> MetricCatalog | None:
        """The catalog of a group's fragment metrics, or None when it has none."""
        space: MemberSpace | None = None
        metrics: dict[str, CatalogMetric] = {}
        for d in definitions:
            if d.fragment is None or d.member_space is None:
                continue
            space = space or d.member_space
            synonyms = tuple(s for s in d.synonyms if s)
            triggers = tuple(t for t in d.triggers if t)
            metrics[d.fragment.name] = CatalogMetric(d.fragment, d.description, synonyms, triggers)
        return cls(space, metrics) if space is not None and metrics else None

    def phrases(self) -> list[str]:
        """Every phrase the metrics answer to: their names, triggers (or synonyms) and presets."""
        return [
            *(
                p
                for name, m in self.metrics.items()
                for p in (*definition_terms(name, m.triggers, m.synonyms), *m.fragment.presets)
            ),
        ]

    def describe(self, values: ValueResolver, sample_limit: int, question: str = "") -> dict[str, Any]:
        """A JSON-ready description for the model, with stored values when the resolver lists them.

        A class with more values than ``sample_limit`` is shown as a sample, the values that share a
        word with ``question`` first, and marked ``values_complete: false``: a value the question
        names may still exist (the grounder checks it against the index, not against this list).
        """
        listing = values if isinstance(values, ValueCatalog) else None

        def samples(cls_name: str) -> dict[str, Any]:
            if listing is None or not cls_name:
                return {"values": []}
            stored = listing.labels(cls_name, _RANKED_MAX)
            if len(stored) <= sample_limit:
                return {"values": stored}
            ranked = sorted(stored, key=lambda v: -relevance(question, v))  # stable: ties keep their order
            return {"values": ranked[:sample_limit], "values_complete": False}

        dims = {
            name: {
                "numeric": name in self.space.numeric,
                **({"values": []} if name in self.space.numeric else samples(name)),
            }
            for name in self.space.dimensions
        }
        return {
            "member": {"subject": list(self.space.subject), "dimensions": dims},
            "metrics": [self._describe_metric(m, samples, self._row_dimensions(m)) for m in self.metrics.values()],
        }

    def _row_dimensions(self, m: CatalogMetric) -> list[str]:
        """Dimensions stored on this metric's own fact rows (reached through one of its joins)."""
        tables = {j.table for j in m.fragment.joins}
        return sorted(d for d, j in self.space.dimension_joins.items() if j.table in tables)

    @staticmethod
    def _describe_metric(m: CatalogMetric, samples: Any, row_dimensions: list[str]) -> dict[str, Any]:
        params = []
        for p in m.fragment.parameters.values():
            entry: dict[str, Any] = {"name": p.name, "type": p.type.value}
            if p.default is not None:
                entry["default"] = p.default
            if p.minimum is not None or p.maximum is not None:
                entry["range"] = [p.minimum, p.maximum]
            if p.allowed_values:
                entry["allowed_values"] = list(p.allowed_values)
            if p.type is ParamType.NUMBER:
                # How the metric compares this number: the question must compare the same way.
                entry["compares"] = sorted({f.op.value for f in m.fragment.filters if f.param == p.name})
            if p.type is ParamType.ENTITY:
                entry.update(samples(p.entity_class))
            params.append(entry)
        return {
            "name": m.fragment.name,
            "description": m.description,
            "phrasings": list(m.synonyms),
            "parameters": params,
            "presets": {name: bindings for name, bindings in m.fragment.presets.items()},
            "measures": sorted(m.fragment.measures),
            "row_dimensions": row_dimensions,
        }

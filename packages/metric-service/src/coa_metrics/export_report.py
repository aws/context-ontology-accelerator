# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What an export answers beside its file: readable objects the file doesn't hold.

Every readable object is either in the file or named in ``losses``, the reason naming the format that carries it.
Hidden objects are neither named nor counted. ``withheld`` remains zero for a readable namespace, preserving the
response shape; when the readable namespace can't be read it is null, never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog
from coa_common.governed_model.catalog import Catalog

from coa_metrics import governed_sides, metric_grant, readable_catalog
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricNeptuneClient

logger = structlog.get_logger(__name__)

UNKNOWN = {
    "object": "governed store",
    "path": "store",
    "reason": "unavailable",
    "message": "the namespace's readable objects could not be read: this export can't say what the file doesn't hold",
}

_MESSAGES = {
    "graph_source": "a graph object; it is exported in the COA-native format (ExportMetrics documentFormat=coa-native)",
    "sql_object": "an SQL definition; it is exported in Ossie (ExportMetrics documentFormat=ossie)",
    "legacy_metric": "a metric of the metric store; it is exported as a metric-record file "
    "(ExportMetrics documentFormat=metric-records) "
    "and in OSI 1.0 (export-osi)",
}


@dataclass(frozen=True)
class Namespace:
    """What a caller may read of one namespace (``kind:name`` -> loss reason), with report availability."""

    readable: dict[str, str]
    withheld: int | None

    def losses(self, carried: set[str]) -> list[dict[str, str]]:
        """The losses of a file holding ``carried``: every readable object it doesn't hold, by object."""
        if self.withheld is None:
            return [UNKNOWN]
        return [
            {"object": obj, "path": obj.split(":", 1)[0], "reason": reason, "message": _MESSAGES[reason]}
            for obj, reason in sorted(self.readable.items())
            if obj not in carried
        ]

    def report(self, carried: set[str]) -> dict[str, Any]:
        """The response members beside a file holding ``carried``."""
        return {"losses": self.losses(carried), "withheld": self.withheld}

    def metric_store_report(self, carried: set[str], *, scoped: bool = False) -> dict[str, Any]:
        """The report for a metric-store file: a named export reports nothing beside its selected names."""
        return {"losses": [], "withheld": 0} if scoped and self.withheld is not None else self.report(carried)


def read(catalog: Catalog, namespace: str, grant: metric_grant.MetricGrant) -> Namespace:
    """The namespace as ``catalog`` (the one ``grant`` lets its caller read) and the metric store hold it."""
    graph = governed_sides.graph_objects(catalog, namespace).keys()
    readable: dict[str, str] = {}
    for row in catalog.listing(namespace):
        if row.status == "ok":
            name = catalog.stored_document(namespace, row).get("name", row.key)
            readable[f"{row.kind}:{name}"] = "graph_source" if (row.kind, row.key) in graph else "sql_object"
    stored, _ = _metric_store(namespace, grant)
    for name, reason in stored.items():
        readable.setdefault(f"metric:{name}", reason)
    return Namespace(readable=readable, withheld=0)


def _metric_store(namespace: str, grant: metric_grant.MetricGrant) -> tuple[dict[str, str], set[str]]:
    """Each readable metric-store metric's loss reason; hidden names are never enumerated for reporting."""
    scoped = grant.readable_names
    if scoped is not None:
        metrics = MetricNeptuneClient().get_metrics_bulk(namespace, names=scoped) if scoped else []
        return dict.fromkeys((metric.name for metric in metrics if grant.permits(metric.name)), "legacy_metric"), set()
    names = set(MetricNeptuneClient().list_metric_names(namespace, limit=10_000))
    grant.hidden(sorted(names))  # report mode keeps its private operator signal
    return dict.fromkeys(names, "legacy_metric"), set()


UNREADABLE = Namespace(readable={}, withheld=None)


def read_or_unknown(namespace: str, grant: metric_grant.MetricGrant, catalog: Catalog | None = None) -> Namespace:
    """:func:`read` over ``catalog`` (else the namespace's governed store); :data:`UNREADABLE` when it can't be read."""
    try:
        return read(catalog, namespace, grant) if catalog is not None else read_namespace(namespace, grant)
    except Exception as exc:
        logger.warning("export_report_unavailable", namespace=namespace, error=type(exc).__name__)
        return UNREADABLE


def read_namespace(namespace: str, grant: metric_grant.MetricGrant) -> Namespace:
    """:func:`read` over the namespace's governed store, for an export that holds no catalog of its own."""
    return read(readable_catalog.readable(NeptuneEnvelopeStore([namespace]), namespace, grant), namespace, grant)

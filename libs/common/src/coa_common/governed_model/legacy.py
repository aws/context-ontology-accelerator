# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Legacy records and old clients.

- main's full-SELECT records import as metrics with ``measure.sqlStatement`` and keep their
  ``metricId``; every dialect variant is kept verbatim, never reconciled.
- Every record has a persisted ``metricId`` before writes open.
- ``list_metrics_page`` is the ListMetrics view an old strict client reads. Under the
  By default (listing is opt-in), metrics without an authored expression appear
  only when the caller opts in.
- ``export_namespace`` never emits an unreadable record: it goes to the loss report.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from coa_common.governed_model import _shape
from coa_common.governed_model.catalog import KINDS
from coa_common.governed_model.metrics import Metric, SqlStatementMeasure, canonical_metric_request, encode_metric
from coa_common.governed_model.refusals import BACKFILL_PENDING, CORRUPT_RECORD, DUPLICATE_NAME, ModelError


class WriteGate:
    """Writes and calls open in a namespace only when every existing record has a metricId."""

    def open_for(self, records: list[dict[str, Any]]) -> bool:
        """Whether every record already carries a persisted ``metricId``."""
        return all(isinstance(r.get("metricId"), str) and r["metricId"] for r in records)


def backfill_metric_ids(records: list[dict[str, Any]], new_id: Callable[[], str]) -> list[dict[str, Any]]:
    """Return copies of ``records`` with a one-time ``metricId`` where one is missing."""
    return [r if r.get("metricId") else {**r, "metricId": new_id()} for r in records]


def import_legacy_metrics(catalog: Any, namespace: str, records: list[dict[str, Any]], principal: str) -> list[Metric]:
    """Import main's records as sqlStatement metrics under their own ids, all or nothing."""
    if not WriteGate().open_for(records):
        raise ModelError(BACKFILL_PENDING, "every legacy record needs a persisted metricId before writes open")
    imported: list[Metric] = []

    def write() -> None:
        for record in records:
            doc = canonical_metric_request({k: v for k, v in record.items() if k != "metricId"})
            imported.append(catalog.create_metric(namespace, doc, principal, metric_id=record["metricId"]))

    with catalog.tolerating_ambiguity():  # main's records are already stored and served as they are
        catalog.atomically(write)
    return imported


def _legacy_item(metric: Metric, measure: SqlStatementMeasure) -> dict[str, Any]:
    item: dict[str, Any] = {
        "metricId": metric.metric_id,
        "name": metric.name,
        "description": metric.description or "",
        "expression": {"dialects": [{"dialect": d, "expression": e} for d, e in measure.dialects]},
        "dataSourceId": measure.data_source_id,
        "sourceTable": measure.source_table,
    }
    optional = {"defaultTimeGrain": metric.default_time_grain, "returnType": metric.return_type}
    item.update({k: v for k, v in optional.items() if v is not None})
    return item


def _target_item(metric: Metric) -> dict[str, Any]:
    return {"metricId": metric.metric_id, **encode_metric(metric)}


def list_metrics_page(catalog: Any, namespace: str, include_expressionless: bool = False) -> list[dict[str, Any]]:
    """The ListMetrics items: legacy metrics always; target metrics only on opt-in."""
    page = []
    for metric in catalog.metrics(namespace):
        if isinstance(metric.measure, SqlStatementMeasure):
            page.append(_legacy_item(metric, metric.measure))
        elif include_expressionless:
            page.append(_target_item(metric))
    return page


def export_namespace(catalog: Any, namespace: str) -> dict[str, list[dict[str, Any]]]:
    """Every readable object's stored document, plus a loss report of the records that cannot be read."""
    documents, loss = [], []
    for row in catalog.listing(namespace):
        if row.status != "ok":
            loss.append({"kind": row.kind, "key": row.key, "code": row.code})
            continue
        documents.append({"kind": row.kind, "key": row.key, "document": catalog.stored_document(namespace, row)})
    return {"documents": documents, "loss": loss}


def _import_one(catalog: Any, namespace: str, item: dict[str, Any], principal: str) -> None:
    kind, key, doc = item["kind"], item["key"], item["document"]
    writers: dict[str, Callable[[], Any]] = {
        "dataset": lambda: catalog.create_dataset(namespace, doc),
        "relationship": lambda: catalog.create_relationship(namespace, doc),
        "entity": lambda: catalog.create_entity(namespace, doc, entity_id=key),
        "segment": lambda: catalog.create_segment(namespace, doc, segment_id=key),
        "metric": lambda: catalog.create_metric(namespace, doc, principal, metric_id=key),
    }
    writers[kind]()


def _refuse_repeats(items: list[dict[str, Any]]) -> None:
    """One write names each record once: a second copy would silently win over the first (or merge with it).

    A record without a key is a new object that gets its own, so it never repeats another.
    """
    seen: set[tuple[str, str]] = set()
    for item in (item for item in items if item.get("key")):
        if (item["kind"], item["key"]) in seen:
            named = f"{item['kind']} {_shape.preview(item['key'])}"
            raise ModelError(DUPLICATE_NAME, f"{named} is named twice in one import")
        seen.add((item["kind"], item["key"]))


def _widens(catalog: Any, namespace: str, item: dict[str, Any]) -> bool:
    """Whether a replaced dataset only gains fields: it is then updated in place, keeping what stands on it."""
    if item["kind"] != "dataset" or not isinstance(item["document"], dict):
        return False
    stored = catalog.stored_document(namespace, _row(catalog, namespace, "dataset", item["key"]))
    new = item["document"]
    rest = {k: v for k, v in new.items() if k != "fields"} == {k: v for k, v in stored.items() if k != "fields"}
    fields = new.get("fields") or []
    return (
        rest and all(f in fields for f in stored.get("fields") or []) and len(fields) > len(stored.get("fields") or [])
    )


def _row(catalog: Any, namespace: str, kind: str, key: str) -> Any:
    return next(r for r in catalog.listing(namespace) if r.kind == kind and r.key == key)


def import_namespace(
    catalog: Any, namespace: str, exported: dict[str, Any], principal: str, *, replace: bool = False
) -> dict[str, Any]:
    """Import an export into ``namespace`` in dependency order, keeping ids; all or nothing.

    An export with a loss report is refused: importing it would silently drop those records.
    The importing principal becomes ``definedBy`` and ``updatedBy``. With ``replace``, each imported
    record that already exists is removed first, as one change inside the same write; a dataset that only gains
    fields, and a segment, is updated in place instead (a new revision), so the entities, segments, relationships
    and metrics that stand on it stay. An in-place change that would leave one of them broken is refused ``in_use``.
    """
    if exported.get("loss"):
        raise ModelError(CORRUPT_RECORD, f"the export lost {len(exported['loss'])} records; refusing a partial import")
    order = {kind: i for i, kind in enumerate(KINDS)}
    items = sorted(exported["documents"], key=lambda d: order[d["kind"]])
    _refuse_repeats(items)
    existing = set(catalog.record_keys(namespace))
    rewritten = {(namespace, i["kind"], i["key"]) for i in items if (i["kind"], i["key"]) in existing}

    def write() -> None:
        widened: set[tuple[str, str]] = set()
        if replace:
            widened = {
                (i["kind"], i["key"])
                for i in items
                if (i["kind"], i["key"]) in existing and _widens(catalog, namespace, i)
            }
            # A segment is referenced by metrics, so deleting it first would refuse every edit of a used one:
            # it is updated in place, and the write is refused only if a metric no longer holds. When the import
            # also recreates what a segment stands on (a dataset, entity or relationship), the whole set is
            # deleted and recreated together, as before, since those cannot be deleted under a kept segment.
            foundations = {"dataset", "entity", "relationship"}
            if not any(i["kind"] in foundations and (i["kind"], i["key"]) in existing - widened for i in items):
                widened |= {
                    (i["kind"], i["key"]) for i in items if i["kind"] == "segment" and (i["kind"], i["key"]) in existing
                }
            replaced = [(i["kind"], i["key"]) for i in items if (i["kind"], i["key"]) in existing - widened]
            superseded.update(catalog.stored_objects(namespace, replaced))
            catalog.delete_all(namespace, replaced)
        with catalog.replacing(superseded):  # a phrase a replaced object already answered to is not new ambiguity
            for item in items:
                if (item["kind"], item["key"]) in widened:
                    revision = catalog.revision(namespace, item["kind"], item["key"])
                    catalog.update(
                        namespace,
                        item["kind"],
                        item["key"],
                        item["document"],
                        revision,
                        principal,
                        tolerate_existing=True,
                    )
                else:
                    _import_one(catalog, namespace, item, principal)

    superseded: dict[tuple[str, str], Any] = {}
    with catalog.rewriting(rewritten):  # a key an earlier build stored is written again as it was
        catalog.atomically(write)
    return {"imported": len(items), "refused": []}

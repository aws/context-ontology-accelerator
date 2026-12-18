# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared caller-found validation, protected catalog admission and commit publication."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, NoReturn

import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import export_namespace, import_namespace
from coa_common.governed_model.refusals import DUPLICATE_NAME, REVISION_CONFLICT, ModelError
from coa_common.governed_model.sources import source_from_record
from coa_common.response import get_caller_identity
from coa_control_plane_server.models.metric_document_format import (  # type: ignore[import-untyped]
    MetricDocumentFormat,
)

from coa_metrics import export_report, governed_sides, metric_grant, ossie, readable_catalog, sql_contract
from coa_metrics.api import (
    create_metric,
    evaluate_metrics,
    governed_import,
    governed_tables,
    interchange,
    metric_records,
    metric_writer,
)
from coa_metrics.api.import_s3_key import upload_owner
from coa_metrics.api.model_transport import Refused, document_text, governed_body, governed_file
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricDefinition
from coa_metrics.source_status import SourceValidationUnavailableError

logger = structlog.get_logger(__name__)


class Mode(Enum):
    """The scoped validation, protected preflight and durable commit phases."""

    VALIDATE = "validate"
    PREFLIGHT = "preflight"
    COMMIT = "commit"


Run = Callable[[Catalog, Mode, readable_catalog.Outside], dict[str, Any]]


@dataclass(frozen=True)
class WriteTarget:
    """A caller-named metric or segment, retaining only an explicitly supplied object key."""

    name: str
    object_id: str = ""
    kind: Literal["metric", "segment"] = "metric"


def authorize_write_targets(grant: metric_grant.MetricGrant, targets: list[WriteTarget]) -> metric_grant.MetricGrant:
    """Require current permission for every explicit target before catalog or conflict reads.

    for_caller has already resolved this grant before file or source I/O. Target extraction precedes catalog
    construction and conflict reads, and does not turn service-generated keys into caller-supplied authority.
    """
    for target in targets:
        grant.require_write(target.name, target.object_id, kind=target.kind)
    return grant


def _document_targets(documents: list[dict[str, Any]]) -> list[WriteTarget]:
    return [
        WriteTarget(
            name=str(row["document"].get("name") or ""),
            object_id=row["key"] if isinstance(row.get("key"), str) else "",
            kind=row["kind"],
        )
        for row in documents
        if row.get("kind") in ("metric", "segment") and isinstance(row.get("document"), dict)
    ]


@dataclass
class ImportAttempt:
    """One catalog transaction with publication after its successful outer commit."""

    namespace: str
    grant: metric_grant.MetricGrant
    items: dict[str, dict[str, Any]]
    full: Catalog = field(init=False)
    outside: readable_catalog.Outside = field(init=False)
    pending: list[MetricDefinition] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        """Register approved sources and identify objects outside the caller grant."""
        self.full = Catalog(store=NeptuneEnvelopeStore([self.namespace]), require_segment_semantics=True)
        self._register(self.full)
        self.outside = readable_catalog.outside_grant(self.full, self.namespace, self.grant)

    def _register(self, catalog: Catalog) -> None:
        for item in self.items.values():
            catalog.register_source(self.namespace, source_from_record(item))

    def defer(self, admitted: list[create_metric.Admitted]) -> None:
        """Stage admitted metric publication until the transaction commits."""
        self.pending.extend(item.metric for item in admitted)

    def conflicts(self, mode: Mode) -> Callable[[str, str], bool]:
        """Read conflicts from caller-found validation or the protected commit view."""

        def exists(namespace: str, name: str) -> bool:
            if mode is Mode.VALIDATE and not self.grant.permits(name):
                return False
            return create_metric._get_neptune().get_metric(namespace, name) is not None

        return exists

    def execute(self, documents: list[dict[str, Any]], run: Run, *, checking: bool = False) -> dict[str, Any]:
        """Run the common admission algorithm and flush only durable publications."""
        try:
            if checking:
                return self._validate(documents, run)
            if self.outside.keys:
                collision = readable_catalog.colliding(self.outside, documents)
                if collision is not None:
                    raise collision
                view = readable_catalog.readable(
                    self.full.store, self.namespace, self.grant, require_segment_semantics=True
                )
                self._register(view)
                readable_catalog.dry_run(view, lambda: run(view, Mode.PREFLIGHT, self.outside))
            reports: list[dict[str, Any]] = []
            self.full.atomically(lambda: reports.append(run(self.full, Mode.COMMIT, self.outside)))
            self._publish()
            return reports[0]
        except ModelError as exc:
            shown = readable_catalog.redacted(exc, self.outside)
            body = {**interchange._refusal(exc)[1], **shown}
            raise Refused(400, body) from exc
        finally:
            self.pending.clear()

    def _validate(self, documents: list[dict[str, Any]], run: Run) -> dict[str, Any]:
        found = readable_catalog.as_found(self.full, self.namespace, self.grant, require_segment_semantics=True)
        self._register(found)
        reports: list[dict[str, Any]] = []

        def attempt() -> None:
            readable_catalog.drop_hidden(self.full, self.namespace, self.grant)
            clash = governed_import._metric_store_clash(self.namespace, documents, found, self.grant.permits)
            if clash is not None:
                raise clash
            reports.append(run(found, Mode.VALIDATE, readable_catalog.Outside()))

        readable_catalog.dry_run(found, attempt)
        report = reports[0]
        warnings = [*report.get("warnings", []), *report.get("conversions", [])]
        return {
            "valid": True,
            **({"warnings": warnings} if warnings else {}),
            **({"losses": report["losses"]} if report.get("losses") else {}),
        }

    def _publish(self) -> None:
        if not self.pending:
            return
        try:
            create_metric.publish(self.namespace, list(self.pending))
        except Exception as exc:  # best-effort, after the durable transaction; never turn it into a retry
            logger.warning("metric_import_publish_failed", namespace=self.namespace, error=type(exc).__name__)


def _raise_response(response: dict[str, Any]) -> NoReturn:
    raise Refused(response["statusCode"], json.loads(response["body"]))


def _validation_refusal(body: dict[str, Any]) -> dict[str, Any]:
    members = ("code", "message", "path", "rule", "refusals", "losses")
    return {"valid": False, **{k: v for k, v in body.items() if k in members}}


def import_document(
    event: dict[str, Any],
    body: dict[str, Any],
    document_format: MetricDocumentFormat,
    namespace: str,
    grant: metric_grant.MetricGrant,
) -> dict[str, Any]:
    """Translate codec refusals into the unified import or validation response."""
    checking = body.get("dryRun") is True
    try:
        return _import_document(event, body, document_format, namespace, grant, checking)
    except metric_grant.GrantRefusedError:
        raise
    except interchange._Refused as exc:
        refused = Refused(*exc.answer)
    except Refused as exc:
        refused = exc
    except ModelError as exc:
        refused = Refused(*interchange._refusal(exc))
    except ossie.FragmentsNotWritten as exc:
        raise Refused(503, {"message": str(exc)}) from exc
    except SourceValidationUnavailableError as exc:
        logger.error("metric_import_source_validation_unavailable", namespace=namespace, error=type(exc).__name__)
        raise Refused(503, {"message": "Data source validation is unavailable — try again later"}) from exc
    except Exception as exc:
        logger.warning("metric_import_unavailable", namespace=namespace, error=type(exc).__name__, exc_info=True)
        raise Refused(503, {"message": "the metric catalog is unavailable; retry later"}) from exc
    if document_format == MetricDocumentFormat.METRIC_MINUS_RECORDS and refused.body.get("code") == REVISION_CONFLICT:
        refused = Refused(
            409,
            {
                **refused.body,
                "message": "The namespace's metrics changed while the file was written; none was imported, retry",
            },
        )
    if checking and refused.status in (400, 409) and ("code" in refused.body or "refusals" in refused.body):
        return _validation_refusal(refused.body)
    raise refused


def _import_document(
    event: dict[str, Any],
    body: dict[str, Any],
    document_format: MetricDocumentFormat,
    namespace: str,
    grant: metric_grant.MetricGrant,
    checking: bool,
) -> dict[str, Any]:
    principal = get_caller_identity(event)
    if document_format == MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS:
        values = (
            governed_body(body)
            if "documents" in body
            else governed_file(document_text(namespace, body, document_format, upload_owner(event)), body)
        )
        grant = authorize_write_targets(grant, _document_targets(values["documents"]))
        items = interchange._registered_items(namespace, {values["dataSourceId"]}, single=True, approved=False)
        attempt = ImportAttempt(namespace, grant, items)
        exported = {"documents": values["documents"], "loss": values.get("loss", [])}

        def governed(catalog: Catalog, mode: Mode, outside: readable_catalog.Outside) -> dict[str, Any]:
            sql_contract.require_statements(exported["documents"])
            report = import_namespace(catalog, namespace, exported, principal, replace=values.get("replace", False))
            # The import's own checks first, then the metric create gate's (source approval, then each dataset's
            # table): a refusal of either rolls the write back, and validation answers in the same order.
            absent = governed_tables.write_refusal(namespace, items, exported["documents"], values["dataSourceId"])
            if absent is not None:
                raise absent
            return report

        return attempt.execute(exported["documents"], governed, checking=checking)
    text = document_text(namespace, body, document_format, upload_owner(event))
    if document_format == MetricDocumentFormat.METRIC_MINUS_RECORDS:
        return _records(namespace, grant, principal, text, checking)
    if document_format in (MetricDocumentFormat.COA_MINUS_NATIVE, MetricDocumentFormat.OSSIE):
        return _interchange(namespace, grant, principal, text, body, document_format, checking)
    raise Refused(400, {"message": "no import converter for the selected documentFormat"})


def _records(
    namespace: str, grant: metric_grant.MetricGrant, principal: str, text: str, checking: bool
) -> dict[str, Any]:
    try:
        plain, exact = metric_records._parsed(text)
    except ValueError as exc:
        _raise_response(metric_records._refused([metric_records.Refusal("", "unreadable_file", str(exc))]))
    records = metric_records._records(plain)
    if isinstance(records, metric_records.Refusal):
        _raise_response(metric_records._refused([records]))
    grant = authorize_write_targets(
        grant, [WriteTarget(str(record.get("name") or "")) for record in records if isinstance(record, dict)]
    )
    invalid = metric_records._invalid_records(records, exact["metrics"], principal)
    if invalid:
        _raise_response(metric_records._refused(invalid))
    attempt = ImportAttempt(namespace, grant, {})

    def run(catalog: Catalog, mode: Mode, outside: readable_catalog.Outside) -> dict[str, Any]:
        return _record_batch(attempt, catalog, mode, records, exact["metrics"], principal)

    # Record names are checked through the same protected/scoped conflict policy, not envelope keys.
    try:
        return attempt.execute([], run, checking=checking)
    except metric_grant.GrantRefusedError:
        raise
    except Refused as exc:
        if exc.body.get("code") != DUPLICATE_NAME:
            raise
        # A main-store writer may take a name after admission but before the outer flush. Use the same
        # protected conflict reader to attach the refusal to its record after the atomic attempt rolls back.
        exists = attempt.conflicts(Mode.COMMIT)
        refusals = [
            metric_records.Refusal(f"/metrics/{index}/name", "already_exists", exc.body["message"])
            for index, record in enumerate(records)
            if isinstance(record, dict) and isinstance(record.get("name"), str) and exists(namespace, record["name"])
        ]
        if refusals:
            _raise_response(metric_records._refused(refusals))
        raise
    except Exception as exc:
        logger.warning("metric_records_write_failed", namespace=namespace, error=type(exc).__name__)
        raise Refused(503, {"message": "The metrics could not be written; none was imported"}) from exc


def _record_batch(
    attempt: ImportAttempt,
    catalog: Catalog,
    mode: Mode,
    records: list[Any],
    exact: list[Any],
    principal: str,
) -> dict[str, Any]:
    writer = metric_writer.MetricWriter.within(catalog, attempt.namespace)
    writer._register(governed_sides.named_source_ids(catalog, attempt.namespace))
    outcome = metric_records._admit_all(writer, records, exact, principal, conflict_exists=attempt.conflicts(mode))
    if isinstance(outcome, dict):
        _raise_response(outcome)
    if outcome and isinstance(outcome[0], metric_records.Refusal):
        _raise_response(metric_records._refused(outcome))  # type: ignore[arg-type]
    admitted: list[create_metric.Admitted] = outcome  # type: ignore[assignment]
    stopped = metric_records._write_all(writer, admitted, principal)
    if stopped is not None:
        _raise_response(stopped)
    if mode is Mode.COMMIT:
        attempt.defer(admitted)
    return {"created": [item.metric.name for item in admitted], "warnings": metric_records._warnings(admitted)}


def _interchange(
    namespace: str,
    grant: metric_grant.MetricGrant,
    principal: str,
    text: str,
    body: dict[str, Any],
    document_format: MetricDocumentFormat,
    checking: bool,
) -> dict[str, Any]:
    from coa_metrics import coa_native, ossie

    native = document_format == MetricDocumentFormat.COA_MINUS_NATIVE
    documents = interchange._native_documents(text) if native else ossie.keyed_documents(text)
    grant = authorize_write_targets(grant, _document_targets(documents))
    resolved = interchange._resolved(
        interchange._native_resolved if native else interchange._ossie_resolved, namespace, text
    )
    wanted = (
        interchange._native_source_ids(resolved)
        if native
        else interchange._ossie_source_ids(resolved, body.get("dataSourceId"))
    )
    attempt = ImportAttempt(namespace, grant, interchange._registered_items(namespace, wanted))

    def run(catalog: Catalog, mode: Mode, outside: readable_catalog.Outside) -> dict[str, Any]:
        if native:
            return coa_native.import_coa_native(resolved, catalog, namespace, principal, outside.hides_path)
        fragments = metric_records.FragmentRecords(
            catalog,
            namespace,
            principal,
            checking=mode is not Mode.COMMIT,
            conflict_exists=attempt.conflicts(mode),
            after_commit=attempt.defer,
        )
        return interchange._ossie_report(
            ossie.import_ossie(
                resolved,
                catalog,
                namespace,
                principal,
                data_source_id=body.get("dataSourceId"),
                accept_losses=body.get("acceptLosses") is True,
                fragments=fragments,
            )
        )

    return attempt.execute(documents, run, checking=checking)


def export_governed(event: dict[str, Any], grant: metric_grant.MetricGrant) -> dict[str, Any]:
    """Export readable raw governed documents against one approved source."""
    namespace = str((event.get("pathParameters") or {}).get("namespaceId", ""))
    query = event.get("queryStringParameters") or {}
    source_id = query["dataSourceId"]
    try:
        item = interchange._registered_items(namespace, {source_id}, single=True)[source_id]
    except interchange._Refused as exc:
        raise Refused(*exc.answer) from exc

    def read(catalog: Catalog) -> tuple[int, dict[str, Any]]:
        objects = export_report.read_or_unknown(namespace, grant, catalog)
        visible, withheld = readable_catalog.for_export(catalog, namespace)
        visible.register_source(namespace, source_from_record(item))
        if governed_sides.named_source_ids(visible, namespace) - {source_id}:
            return 400, {
                "code": "multiple_data_sources",
                "message": "the visible namespace uses multiple data sources; export another document format",
            }
        exported = export_namespace(visible, namespace)
        carried = {f"{row['kind']}:{row['document'].get('name', row['key'])}" for row in exported["documents"]}
        report = objects.report(carried)
        report["losses"] = interchange._with_withheld(
            [*report["losses"], *_carried_losses(visible, namespace)], withheld
        )
        text = json.dumps({"dataSourceId": source_id, **exported}, ensure_ascii=False, sort_keys=True)
        return interchange._delivered(namespace, query.get("format", "inline"), text, "governed-documents.json", report)

    try:
        return evaluate_metrics.with_namespace_catalog(namespace, read, grant)
    except ModelError as exc:
        raise Refused(*interchange._refusal(exc)) from exc
    except Exception as exc:
        logger.warning("governed_export_store_unavailable", namespace=namespace, error=type(exc).__name__)
        raise Refused(503, {"message": "the metric catalog is unavailable; retry later"}) from exc


def _carried_losses(catalog: Catalog, namespace: str) -> list[dict[str, str]]:
    rows = [row for row in catalog.listing(namespace) if row.status == "ok"]
    keys = {(row.kind, row.key) for row in rows}
    paths = {f"{row.kind}:{catalog.stored_document(namespace, row).get('name', row.key)}" for row in rows}
    names = {path.split(":", 1)[1] for path in paths if path.startswith("metric:")}
    paths |= set(readable_catalog._carried_paths(catalog, namespace, keys, names))
    return [
        {
            "object": path,
            "path": "carried",
            "reason": "carried_extensions",
            "message": "foreign extensions are not carried by governed-documents; use their interchange format",
        }
        for path in sorted(paths)
        if catalog.carried(namespace, path)
    ]

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ossie and COA-native codecs behind the unified metric transport.

ExportMetrics calls these codec adapters with the already resolved shared grant. ImportMetrics uses their source
binding and transport helpers, then the one protected admission transaction in model_admission.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.governed_model.catalog import KINDS, Catalog
from coa_common.governed_model.metrics import Metric, decode_metric
from coa_common.governed_model.refusals import CORRUPT_RECORD, ModelError
from coa_common.governed_model.sources import source_from_record
from coa_common.response import api_response
from coa_control_plane_server.models.export_format import ExportFormat  # type: ignore[import-untyped]

from coa_metrics import (
    coa_native,
    export_report,
    governed_sides,
    interchange_sources,
    metric_grant,
    metric_reader,
    ossie,
    readable_catalog,
    source_status,
)
from coa_metrics.api import evaluate_metrics, export_osi, metric_records
from coa_metrics.api.evaluate_metrics import with_namespace_catalog
from coa_metrics.api.import_osi import UnreadableUploadError, _read_from_s3
from coa_metrics.api.import_s3_key import IMPORT_S3_KEY_SCOPE_ERROR, is_callers_upload
from coa_metrics.governed_store import (
    fragment_definitions,
    governed_request,
    metric_store_id,
    served_definition,
)
from coa_metrics.neptune_client import MetricDefinition, MetricNeptuneClient

logger = structlog.get_logger(__name__)

Answer = tuple[int, dict[str, Any]]
Resolver = Callable[[str, str], str]
SourceRows = dict[str, dict[str, Any]]
Exporter = Callable[
    [Catalog, str, str, frozenset[str], SourceRows, metric_grant.MetricGrant, export_report.Namespace], Answer
]
_MEMBERS = ("content", "s3Key", "dataSourceId")


class _Refused(Exception):
    """A request step's refusal, carrying the response to send."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        super().__init__(body.get("message", ""))
        self.answer = status, body
        self.response = api_response(status, body)


def _namespace(event: dict[str, Any]) -> str:
    return str((event.get("pathParameters") or {}).get("namespaceId", ""))


def _refusal(err: ModelError) -> tuple[int, dict[str, Any]]:
    losses = getattr(err, "losses", None)
    shown = readable_catalog.redacted(err, readable_catalog.Outside()) if err.code == CORRUPT_RECORD else {}
    return 400, {"code": err.code, "message": err.message, **({"losses": losses} if losses else {}), **shown}


def _export_format(event: dict[str, Any]) -> str | None:
    """``inline`` (the default) or ``s3``, as ExportOsi takes it; None for anything else."""
    query_params = event.get("queryStringParameters") or {}
    requested = query_params.get("format", ExportFormat.INLINE)
    return requested if requested in (ExportFormat.INLINE, ExportFormat.S3) else None


def _delivered(
    namespace: str,
    export_format: str,
    text: str,
    filename: str,
    report: dict[str, Any],
    content_type: str = "application/json",
) -> Answer:
    """The document inline, or written to the OSI bucket with a pre-signed download URL."""
    if export_format != ExportFormat.S3:
        return 200, {"content": text, **report}
    written = export_osi._write_to_s3(namespace, text, filename=filename, content_type=content_type)
    if written is None:
        return 500, {"message": "Failed to write export to S3"}
    return 200, {**written, **report}


_OUTSIDE_GRANT = "not exported: it uses a segment outside your grant"


def _with_withheld(losses: list[dict[str, str]], withheld: list[str]) -> list[dict[str, str]]:
    """The export's losses with each withheld metric named, in the report's own order."""
    named = [{"object": f"metric:{name}", "path": "record", "reason": "outside_grant", "message": _OUTSIDE_GRANT}
             for name in withheld]  # fmt: skip
    order = ("object", "path", "reason", "message")
    return sorted([*losses, *named], key=lambda loss: [loss[k] for k in order])


def _legacy_store(catalog: Catalog, namespace: str, grant: metric_grant.MetricGrant) -> dict[str, str]:
    """Each metric the file holds only on request, or never, with its loss reason.

    A fragment metric is a ``fragment_metric`` loss unless the export asks for fragment metrics. A raw SQL metric only
    main wrote (a metric-store subject without a governed metric) is a ``legacy_metric`` loss; a governed raw SQL
    metric's subject is its own projection. A metric the caller's grant hides is left out, as one that does not exist.
    """
    governed = {
        str(catalog.stored_document(namespace, row).get("name"))
        for row in catalog.listing(namespace)
        if row.kind == "metric" and row.status == "ok"
    }
    scoped = grant.readable_names
    names = None if scoped is None else list(scoped)  # a scoped grant scopes the read: no hidden definition is parsed
    subjects = [] if names == [] else MetricNeptuneClient().get_metrics_bulk(namespace, names=names)
    held = {m.name: "legacy_metric" for m in subjects if m.name not in governed}
    held |= {m.name: "fragment_metric" for m in fragment_definitions(namespace, names)}
    hidden = set(grant.hidden(sorted(held)))
    return {name: reason for name, reason in held.items() if name not in hidden}


def _fragment_metrics(catalog: Catalog, namespace: str, legacy_store: dict[str, str]) -> list[ossie.FragmentMetric]:
    """The fragment metrics ``legacy_store`` names (the readable ones), each with its record."""
    return [
        ossie.FragmentMetric(
            name=m.name,
            description=m.description,
            source_table=m.source_table,
            data_source_id=m.data_source_id,
            member_key=m.fragment.member_key,
            record=json.dumps(metric_records.record_of(m), sort_keys=True, ensure_ascii=False),
        )
        for m in fragment_definitions(namespace, sorted(legacy_store))
        if m.fragment is not None and legacy_store.get(m.name) == "fragment_metric"
    ]


def _ossie_answer(
    catalog: Catalog,
    namespace: str,
    export_format: str,
    unregistered: frozenset[str],
    rows: SourceRows,
    grant: metric_grant.MetricGrant,
    objects: export_report.Namespace,
    with_fragments: bool = False,
) -> Answer:
    try:
        legacy_store = _legacy_store(catalog, namespace, grant)
        fragments = _fragment_metrics(catalog, namespace, legacy_store) if with_fragments else []
    except Exception as exc:
        logger.warning(
            "interchange_legacy_store_unavailable", namespace=namespace, error=type(exc).__name__, exc_info=True
        )
        return 503, {"message": "the metric catalog is unavailable; retry later"}
    lost = {name: reason for name, reason in legacy_store.items() if name not in {f.name for f in fragments}}
    try:
        doc, report = ossie.export_ossie(
            catalog,
            namespace,
            name=namespace,
            unregistered=unregistered,
            legacy_store=lost,
            source_rows=rows,
            fragment_metrics=fragments,
        )
    except ModelError as err:
        return _refusal(err)
    # Ossie's own losses already name what it doesn't carry; an unknown report says so beside them.
    unknown = [export_report.UNKNOWN] if objects.withheld is None else []
    report = {**report, "losses": [*report["losses"], *unknown], "withheld": objects.withheld}
    return _delivered(namespace, export_format, ossie.dump(doc), f"{namespace}.ossie.json", report)


_NATIVE_FILES = {  # as: (file suffix, content type, serializer)
    "json": ("coa-native.json", "application/json", coa_native.dump),
    "yaml": ("coa-native.yaml", "application/yaml", coa_native.dump_yaml),
}


@dataclass(frozen=True)
class _NativeSelection:
    """Which COA-native file an export writes: one object (kind and key) or every graph object, and its format."""

    kind: str | None
    key: str | None
    serialization: str

    def answer(
        self,
        catalog: Catalog,
        namespace: str,
        export_format: str,
        unregistered: frozenset[str],
        rows: SourceRows,
        grant: metric_grant.MetricGrant,
        objects: export_report.Namespace,
    ) -> Answer:
        """The file and its report; one object the readable catalog doesn't hold, hidden or missing alike, is 404.

        A one-object file reports nothing lost and nothing withheld: it is that object's own definition.
        """
        doc: dict[str, Any] | None = coa_native.export_coa_native(catalog, namespace, namespace, source_rows=rows)
        report: dict[str, Any] = {"losses": [], "withheld": 0}
        if self.kind is not None and self.key is not None:
            doc = coa_native.one_object(doc or {}, self.kind, self.key)
            if doc is None:
                return 404, {"message": "Object not found in namespace"}
        else:
            carried = {f"{d['kind']}:{d['document'].get('name')}" for d in (doc or {}).get("documents", [])}
            report = objects.report(carried)
        suffix, content_type, serialize = _NATIVE_FILES[self.serialization]
        return _delivered(namespace, export_format, serialize(doc or {}), f"{namespace}.{suffix}", report, content_type)


def _native_selection(query_params: dict[str, Any]) -> _NativeSelection | dict[str, Any]:
    """Native ExportMetrics selection, or the 400 that refuses it: ``kind`` and ``key`` name one object together."""
    kind, key = query_params.get("kind"), query_params.get("key")
    serialization = query_params.get("as", "json")
    if serialization not in _NATIVE_FILES:
        return api_response(400, {"message": "Invalid as. Must be 'json' or 'yaml'."})
    if (kind is None) != (key is None):
        return api_response(400, {"message": "kind and key name one object together; give both or neither"})
    if kind is not None and kind not in KINDS:
        return api_response(400, {"message": f"kind must be one of {', '.join(KINDS)}"})
    if key is not None and not 1 <= len(key) <= 256:
        return api_response(400, {"message": "key must be 1 to 256 characters"})
    return _NativeSelection(kind, key, serialization)


def _register_named_sources(catalog: Catalog, namespace: str) -> tuple[frozenset[str], SourceRows]:
    """Register the sources the records name; return the unregistered ids and the rows the registry returned.

    The unregistered ones' records are losses; the export names the returned rows. The shared registry
    client answers ``{}`` for an unknown source and on a timeout alike, so the loss says both.
    """
    source_ids = governed_sides.named_source_ids(catalog, namespace)  # a failure reading the catalog raises as it is
    try:
        _, items = evaluate_metrics.run_sync(_registered(namespace, source_ids))
    except Exception as exc:
        logger.warning("interchange_registry_unavailable", namespace=namespace, error=type(exc).__name__, exc_info=True)
        raise _Refused(503, {"message": "the sources registry is unavailable; retry later"}) from exc
    for item in items.values():
        if item:
            catalog.register_source(namespace, source_from_record(item))
    unregistered = frozenset(source_id for source_id, item in items.items() if not item)
    return unregistered, {source_id: item for source_id, item in items.items() if item}


def _metric_store_view(catalog: Catalog, namespace: str, grant: metric_grant.MetricGrant) -> None:
    """Show the metric-store SQL metrics in ``catalog`` as governed ones, as a read answers them in ``models``.

    ``metric_reader.merge`` decides which store serves each name. A subject only main wrote is shown under
    ``metric_store_id``. An adopted one is shown under its governed metric's id, one revision on, when the subject no
    longer holds what the governed metric projects. A governed raw SQL metric whose subject is gone is left out.
    The caller runs this inside a write that is always rolled back: nothing is stored.
    """
    scoped = grant.readable_names
    read = [] if scoped == [] else MetricNeptuneClient().get_metrics_bulk(namespace, names=scoped)
    subjects = {m.name: m for m in read if grant.permits_object(m.name, metric_store_id(namespace, m.name))}
    envelopes = _envelopes(catalog, namespace)
    served, kept = metric_reader.merge(namespace, subjects, envelopes)
    shown = {m.metric_id for m in kept} | {s.metric_id for s in served}
    store = catalog.store
    for envelope in envelopes.values():
        if envelope.metric_id not in shown:
            store.delete((namespace, "metric", envelope.metric_id))
    left_out: Counter[str] = Counter()
    for item in served:
        key = (namespace, "metric", item.metric_id)
        adopted = store.get(key) if store.exists(key) else None
        if adopted is not None and not _diverged(item.metric, adopted):
            continue
        try:
            document = governed_request(item.metric)
        except ModelError as err:
            left_out[err.code] += 1
            if adopted is not None:
                store.delete(key)
            continue
        principal = item.metric.defined_by or ""
        revision = item.revision + 1 if adopted is not None else item.revision
        store.put(key, document, revision, {"definedBy": principal, "updatedBy": principal})
    if left_out:  # by code and count only: a metric the grant hides is never named
        logger.info("interchange_metric_store_left_out", namespace=namespace, codes=dict(sorted(left_out.items())))


def _envelopes(catalog: Catalog, namespace: str) -> dict[str, Metric]:
    """Every governed metric ``catalog`` can decode, by name: read as stored, before its sources are registered."""
    out: dict[str, Metric] = {}
    for key in catalog.store.keys(namespace, "metric"):
        try:
            stored = catalog.store.get((namespace, "metric", key))
            principals = (stored.facts.get("definedBy", ""), stored.facts.get("updatedBy", ""))
            metric = decode_metric(stored.document, key, principals, stored.revision)
        except ModelError:
            continue
        out[metric.name] = metric
    return out


def _diverged(subject: MetricDefinition, adopted: Any) -> bool:
    """Whether an adopted metric's subject no longer holds what its governed metric projects."""
    projection = adopted.facts.get("legacy")
    if not isinstance(projection, dict):
        return True
    name = str(adopted.document.get("name"))
    return bool(
        served_definition(name, adopted.document, projection, adopted.facts.get("definedBy") or None) != subject
    )


def _export(
    event: dict[str, Any],
    answer: Exporter,
    *,
    metric_store: bool = False,
    grant: metric_grant.MetricGrant | None = None,
) -> dict[str, Any]:
    namespace, export_format = _namespace(event), _export_format(event)
    if export_format is None:
        return api_response(400, {"message": f"format must be '{ExportFormat.INLINE}' or '{ExportFormat.S3}'"})
    if grant is None:
        try:
            grant = metric_grant.for_caller(event, namespace, "ExportMetrics")
        except metric_grant.GrantRefusedError as refused:
            return refused.response

    def read(catalog: Catalog) -> Answer:
        if not metric_store:
            return exported(catalog)
        answered: list[Answer] = []

        def viewed() -> None:
            try:
                _metric_store_view(catalog, namespace, grant)
            except Exception as exc:
                logger.warning(
                    "interchange_metric_store_unavailable", namespace=namespace, error=type(exc).__name__, exc_info=True
                )
                answered.append((503, {"message": "the metric catalog is unavailable; retry later"}))
                return
            answered.append(exported(catalog))

        readable_catalog.dry_run(catalog, viewed)
        return answered[0]

    def exported(catalog: Catalog) -> Answer:
        objects = export_report.read_or_unknown(namespace, grant, catalog)
        catalog, withheld = readable_catalog.for_export(catalog, namespace)
        try:
            unregistered, rows = _register_named_sources(catalog, namespace)
        except _Refused as refused:
            return refused.answer
        status, reply = answer(catalog, namespace, export_format, unregistered, rows, grant, objects)
        if withheld and status == 200 and "losses" in reply:
            reply["losses"] = _with_withheld(reply["losses"], withheld)
        return status, reply

    return with_namespace_catalog(namespace, read, grant)


def export_ossie_handler(
    event: dict[str, Any], context: Any, *, grant: metric_grant.MetricGrant | None = None
) -> dict[str, Any]:
    """ExportMetrics with documentFormat=ossie[?format=inline|s3&fragmentMetrics=true|false].

    Metric-store SQL metrics are in the file. Fragment metrics are in it only with ``fragmentMetrics=true``, each as a
    native Ossie metric with its record in the COA entry ``fragmentMetric``, which a plain Ossie reader reads as the
    native metric; by default each is a ``fragment_metric`` loss.
    """
    query_params = event.get("queryStringParameters") or {}
    opt_in = query_params.get("fragmentMetrics", "false")
    if opt_in not in ("true", "false"):
        return api_response(400, {"message": "fragmentMetrics must be 'true' or 'false'"})
    return _export(event, partial(_ossie_answer, with_fragments=opt_in == "true"), metric_store=True, grant=grant)


def export_coa_native_handler(
    event: dict[str, Any], context: Any, *, grant: metric_grant.MetricGrant | None = None
) -> dict[str, Any]:
    """ExportMetrics with documentFormat=coa-native[?format=inline|s3&kind=&key=&as=json|yaml]."""
    selection = _native_selection(event.get("queryStringParameters") or {})
    if not isinstance(selection, _NativeSelection):
        return selection
    return _export(event, selection.answer, grant=grant)


def _document_text(namespace: str, body: dict[str, Any], caller: str) -> str:
    """The document, inline or uploaded through GetOsiUploadUrl (the API's WAF refuses request bodies over 8 KB)."""
    if ("content" in body) == ("s3Key" in body):
        both = "content" in body
        raise _Refused(400, {"message": "'content' and 's3Key' are mutually exclusive" if both else "no document"})
    if "content" in body:
        return str(body["content"])
    s3_key = body["s3Key"]
    if not is_callers_upload(s3_key, namespace, caller):
        raise _Refused(400, {"message": IMPORT_S3_KEY_SCOPE_ERROR})
    try:
        return _read_from_s3(s3_key)
    except UnreadableUploadError as exc:
        raise _Refused(400, {"code": "invalid_shape", "message": f"the document is unreadable: {exc}"}) from exc
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code", "") in ("NoSuchKey", "404"):
            raise _Refused(404, {"message": f"no uploaded document at {s3_key}"}) from exc
        logger.warning("interchange_s3_read_failed", namespace=namespace, error=type(exc).__name__)
        raise _Refused(503, {"message": "the upload could not be read; retry later"}) from exc
    except BotoCoreError as exc:  # S3 not reached: a timeout or an endpoint error
        logger.warning("interchange_s3_read_failed", namespace=namespace, error=type(exc).__name__)
        raise _Refused(503, {"message": "the upload could not be read; retry later"}) from exc


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _ossie_source_ids(text: str, data_source_id: str | None) -> set[str]:
    """The sources an Ossie document names (``ossie.referenced_source_ids``), else ``dataSourceId``."""
    named = ossie.referenced_source_ids(_mapping(ossie.load(text)))
    return named | ({data_source_id} if data_source_id else set())


def _native_source_ids(text: str) -> set[str]:
    """The sources a COA-native document's datasets and SQL-statement metrics name."""
    items = _dicts(_mapping(coa_native.load(text)).get("documents"))
    return {
        source_id
        for item in items
        if (source_id := governed_sides.document_source_id(item.get("kind"), item.get("document")))
    }


async def _registered(namespace: str, source_ids: set[str]) -> tuple[bool | None, dict[str, dict[str, Any]]]:
    registry = evaluate_metrics._sources_registry()
    exists = await registry.namespace_exists(namespace)
    return exists, {source_id: await registry.get_source(namespace, source_id) for source_id in sorted(source_ids)}


def _source_map(namespace: str, referenced: set[str], listed: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Each listed source ``namespace`` does not register under its exported id, resolved there by name.

    A listed source whose id ``namespace`` does hold must be that same source, by name and sub-type, or the import is
    409. A source the document references without listing it is left as it is;
    ``_registered_items`` then refuses it as before. The registry list read is uncertain on a timeout or a truncated
    page, so that is 503, never a guess.
    """
    pending = {source_id: entry for source_id, entry in listed.items() if source_id in referenced}
    if not pending:
        return {}

    async def lookups() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]] | None]:
        registry = evaluate_metrics._sources_registry()
        held = {source_id: await registry.get_source(namespace, source_id) for source_id in sorted(pending)}
        missing = any(not item for item in held.values())
        return held, (await registry.list_sources(namespace) if missing else [])

    try:
        held, candidates = evaluate_metrics.run_sync(lookups())
    except Exception as exc:
        logger.warning("interchange_registry_unavailable", namespace=namespace, error=type(exc).__name__, exc_info=True)
        raise _Refused(503, {"message": "the sources registry is unavailable; retry later"}) from exc
    if candidates is None:
        raise _Refused(503, {"message": "the sources registry is unavailable; retry later"})
    try:
        for source_id, row in held.items():
            if row:
                interchange_sources.check_held(source_id, pending[source_id], row, namespace)
        return {
            s: interchange_sources.resolve(s, pending[s], candidates, namespace) for s, row in held.items() if not row
        }
    except interchange_sources.Mismatch as exc:
        raise _Refused(409, {"message": str(exc)}) from exc
    except interchange_sources.Unresolved as exc:
        raise _Refused(404, {"message": str(exc)}) from exc


def _native_resolved(namespace: str, text: str) -> str:
    """The COA-native text with its listed sources resolved in ``namespace``."""
    doc = _mapping(coa_native.load(text))
    mapping = _source_map(namespace, _native_source_ids(text), interchange_sources.listed(doc.get("sources")))
    return coa_native.dump(coa_native.rewrite_source_ids(doc, mapping)) if mapping else text


def _ossie_resolved(namespace: str, text: str) -> str:
    """The Ossie text with its listed sources resolved in ``namespace``."""
    doc = _mapping(ossie.load(text))
    ossie.require_readable_extensions(doc)
    listed = interchange_sources.listed(ossie.model_sources(doc))
    mapping = _source_map(namespace, ossie.referenced_source_ids(doc), listed)
    return ossie.dump(ossie.rewrite_source_ids(doc, mapping)) if mapping else text


def _resolved(resolver: Resolver, namespace: str, text: str) -> str:
    try:
        return resolver(namespace, text)
    except ModelError as err:
        raise _Refused(*_refusal(err)) from err
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:  # RecursionError: nested too deep
        logger.warning("interchange_document_unreadable", namespace=namespace, error=type(exc).__name__)
        raise _Refused(400, {"code": "invalid_shape", "message": "the document is unreadable"}) from exc


def _registered_items(
    namespace: str, wanted: set[str], *, single: bool = False, approved: bool = True
) -> dict[str, dict[str, Any]]:
    """The registry rows of the sources the document names; 404 for an unknown namespace or source.

    ``approved=False`` leaves the approval check to the caller (the governed-documents import runs it after the
    import's own shape checks, as ``governed_tables.write_refusal``).
    """
    try:
        exists, items = evaluate_metrics.run_sync(_registered(namespace, wanted))
    except Exception as exc:
        logger.warning("interchange_registry_unavailable", namespace=namespace, error=type(exc).__name__, exc_info=True)
        raise _Refused(503, {"message": "the sources registry is unavailable; retry later"}) from exc
    if exists is False:
        raise _Refused(404, {"message": f"namespace {namespace!r} was not found"})
    missing = sorted(source_id for source_id, item in items.items() if not item)
    if missing:
        message = (
            f"source {missing[0]!r} is not registered in namespace {namespace!r}"
            if single and len(wanted) == 1
            else f"sources {missing} are not registered in namespace {namespace!r}"
        )
        raise _Refused(404, {"message": message})
    if not approved:
        return items
    unapproved = [
        refusal
        for source_id, item in sorted(items.items())
        if (refusal := source_status.check_registered_source_approved(namespace, source_id, item))
    ]
    if unapproved:
        raise _Refused(400, {"message": "; ".join(unapproved)})
    return items


def _ossie_report(report: dict[str, Any]) -> dict[str, Any]:
    carried = [{"object": c["object"], "vendorName": c["vendor_name"]} for c in report["carried"]]
    return {**report, "carried": carried}


def _native_documents(text: str) -> list[dict[str, Any]]:
    """The file's documents, for the collision check; an unreadable file has none here and is refused by the import."""
    try:
        documents = ossie.load(text).get("documents")
    except (ModelError, ValueError, TypeError, AttributeError):
        return []
    return (
        [d for d in documents if isinstance(d, dict) and {"kind", "key", "document"} <= set(d)]
        if isinstance(documents, list)
        else []
    )

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric-record codec admission and serialization behind ImportMetrics/ExportMetrics.

The file holds CreateMetric records, with exact decimal parsing and complete per-field refusals. The shared import
transaction stages every record and publishes only after the durable outer commit; Ossie fragment records reuse
these checks. ExportMetrics applies the same grant to the record and omission reports.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
import yaml
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import SCHEMA_VALIDATION, ModelError
from coa_common.response import api_response

from coa_metrics import export_report, metric_grant, ossie
from coa_metrics.api import create_metric, export_osi, main_writer, metric_writer
from coa_metrics.api.contract import check_metric_name
from coa_metrics.api.create_metric import Admitted, admit_metric
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.import_osi import UnreadableUploadError, _read_from_s3
from coa_metrics.api.import_s3_key import IMPORT_S3_KEY_SCOPE_ERROR, is_callers_upload
from coa_metrics.neptune_client import MetricDefinition, is_storable_metric_name
from coa_metrics.osi_parser import dump_yaml_text

logger = structlog.get_logger(__name__)

FILE_FORMAT = "coa-metric-records"
MAX_RECORDS = 200  # each record is checked against the source catalog, within one API call
_TOP_LEVEL = frozenset({"format", "metrics"})
_RECORD_FIELDS = (
    "name",
    "description",
    "expression",
    "fragment",
    "dataSourceId",
    "sourceTable",
    "defaultTimeGrain",
    "unit",
    "returnType",
    "aiContext",
    "ontologyConcepts",
)


@dataclass(frozen=True)
class Refusal:
    """One error of a refused file: where it is (a JSON pointer into the file), its code and its message."""

    path: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        """The wire form (ValidationRefusal)."""
        return {"path": self.path, "code": self.code, "message": self.message}


def _located(pointer: str) -> str:
    """``/metrics/1/fragment/filters/0`` as ``metrics[1].fragment.filters[0]``."""
    text = ""
    for token in pointer.strip("/").split("/") if pointer.strip("/") else []:
        text += f"[{token}]" if token.isdigit() else (f".{token}" if text else token)
    return text


def _refusal(path: str, code: str, message: str) -> Refusal:
    return Refusal(path, code, f"{_located(path)}: {message}")


def _refused(refusals: list[Refusal]) -> dict[str, Any]:
    first = refusals[0]
    return api_response(
        400,
        {
            "message": first.message if len(refusals) == 1 else f"{first.message} (and {len(refusals) - 1} more)",
            "code": first.code,
            "path": first.path,
            "refusals": [r.to_dict() for r in refusals],
        },
    )


# ── Reading the file ────────────────────────────────────────────────────


class _ExactLoader(ossie._StrictLoader):
    """Ossie's strict YAML with exact decimals, as CreateMetric reads its JSON body for the fragment's numbers."""


def _exact_float(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> Decimal:
    """A YAML float as an exact decimal; ``.inf`` and ``.nan`` are no number a record holds (ValueError)."""
    text = str(loader.construct_scalar(node))
    try:
        number = Decimal(text.replace("_", ""))
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite():
        raise ValueError(f"the number {text!r} is not a finite decimal")
    return number


_ExactLoader.add_constructor("tag:yaml.org,2002:float", _exact_float)


def _plain(value: Any) -> Any:
    """The exact reading with floats, as CreateMetric reads its JSON body for everything but the fragment."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _parsed(text: str) -> tuple[Any, Any]:
    """The file as plain values and as exact values (one strict reading); ValueError if unreadable.

    A duplicate key, anchor, alias or explicit tag is an ``ossie.ModelError``, a ValueError.
    """
    try:
        exact = json.loads(text, object_pairs_hook=ossie._no_duplicates, parse_float=Decimal)
    except ossie.ModelError:
        raise
    except (ValueError, RecursionError):  # not JSON, a number of more digits than Python reads, or too deep
        try:
            exact = yaml.load(text, Loader=_ExactLoader)  # noqa: S506  (a SafeLoader subclass)
        except (yaml.YAMLError, TypeError, RecursionError) as exc:  # TypeError: a list as a key
            raise ValueError("the file is neither JSON nor YAML") from exc
    try:
        return _plain(exact), exact
    except RecursionError as exc:  # read within the limit, but nested too deep to convert
        raise ValueError("the file is nested too deep") from exc


def _records(document: Any) -> list[Any] | Refusal:
    """The file's records, or the refusal of its envelope."""
    if not isinstance(document, dict):
        return Refusal("", "schema_validation", "the file must be an object with 'format' and 'metrics'")
    unknown = sorted(set(document) - _TOP_LEVEL, key=str)  # key=str: YAML keys may be null or numbers
    if unknown:
        return _refusal(f"/{unknown[0]}", "schema_validation", "unknown member of a metric-record file")
    if document.get("format") != FILE_FORMAT:
        return _refusal("/format", "schema_validation", f"must be '{FILE_FORMAT}'")
    records = document.get("metrics")
    if not isinstance(records, list) or not records:
        return _refusal("/metrics", "schema_validation", "must be a non-empty list of metric records")
    if len(records) > MAX_RECORDS:
        return _refusal("/metrics", "too_many_records", f"at most {MAX_RECORDS} records per file")
    return records


# ── Checking every record ───────────────────────────────────────────────


def _record_refusals(index: int, answer: dict[str, Any]) -> list[Refusal]:
    """CreateMetric's refusal of record ``index``, as file refusals under ``/metrics/<index>``."""
    answered = json.loads(answer.get("body") or "{}")
    at = f"/metrics/{index}"
    if answer.get("statusCode") == 409:
        return [_refusal(f"{at}/name", "already_exists", str(answered.get("message", "")))]
    findings = answered.get("errors") if isinstance(answered.get("errors"), list) else None
    if findings:  # blocking soft-validation findings: each names the check, not a field
        return [_refusal(at, str(f.get("field") or "validation"), str(f.get("message", ""))) for f in findings]
    code = str(answered.get("code") or "invalid_record")  # a 5xx answers for the whole import (_admit_all)
    return [_refusal(f"{at}{answered.get('path') or ''}", code, str(answered.get("message", "")))]


def _duplicate_record(index: int, name: Any, first_index: dict[str, int]) -> Refusal | None:
    if not isinstance(name, str):
        return None
    if name in first_index:
        return _refusal(f"/metrics/{index}/name", "duplicate_name", f"'{name}' is also metrics[{first_index[name]}]")
    first_index[name] = index
    return None


def _invalid_records(plain: list[Any], exact: list[Any], caller: str) -> list[Refusal]:
    """Refuse a wholly malformed batch without constructing the durable catalog.

    As soon as one record passes the lookup-free checks, use normal complete admission instead: it collects
    shape, source and conflict refusals together, preserving per-record error order and the protected reader.
    """
    refusals: list[Refusal] = []
    first_index: dict[str, int] = {}
    for index, (record, exact_record) in enumerate(zip(plain, exact, strict=True)):
        name = record.get("name") if isinstance(record, dict) else None
        duplicate = _duplicate_record(index, name, first_index)
        if duplicate is not None:
            refusals.append(duplicate)
            continue
        try:
            prepared = create_metric.prepare_metric(record, exact_record, caller)
        except RecursionError:
            refusals.append(_refusal(f"/metrics/{index}", "schema_validation", "the record is nested too deep"))
            continue
        if not isinstance(prepared, dict):
            return []
        refusals.extend(_record_refusals(index, prepared))
    return refusals


def _admit_all(
    writer: metric_writer.MetricWriter,
    plain: list[Any],
    exact: list[Any],
    caller: str,
    *,
    conflict_exists: Callable[[str, str], bool] | None = None,
) -> list[Admitted] | list[Refusal] | dict[str, Any]:
    """Every record admitted, in order, or every refusal (CreateMetric's checks plus names unique in the file).

    A name a governed metric holds is refused here too, so the file's every refusal is reported at once. A check
    that can't run now (CreateMetric's 5xx) answers for the whole import: the file can't be judged.
    """
    admitted: list[Admitted] = []
    refusals: list[Refusal] = []
    first_index: dict[str, int] = {}
    for index, (record, exact_record) in enumerate(zip(plain, exact, strict=True)):
        name = record.get("name") if isinstance(record, dict) else None
        duplicate = _duplicate_record(index, name, first_index)
        if duplicate is not None:
            refusals.append(duplicate)
            continue
        answer = _admitted(writer, record, exact_record, caller, conflict_exists=conflict_exists)
        if isinstance(answer, Admitted):
            admitted.append(answer)
        elif int(answer.get("statusCode", 400)) >= 500:
            return answer
        else:
            refusals.extend(_record_refusals(index, answer))
    return refusals or admitted


def _admitted(
    writer: metric_writer.MetricWriter,
    record: Any,
    exact: Any,
    caller: str,
    *,
    conflict_exists: Callable[[str, str], bool] | None = None,
) -> Admitted | dict[str, Any]:
    """CreateMetric's admission of one record; a check that raises is the import's 503 (nothing is written)."""
    namespace = writer.namespace
    try:
        answer = (
            admit_metric(namespace, record, exact, caller)
            if conflict_exists is None
            else admit_metric(namespace, record, exact, caller, conflict_exists=conflict_exists)
        )
        if isinstance(answer, Admitted) and writer.governed(answer.metric.name) is not None:
            name = answer.metric.name
            return api_response(409, {"message": f"Metric '{name}' already exists in namespace '{namespace}'"})
        return answer
    except Exception as exc:
        logger.exception("metric_records_check_failed", namespace=namespace, error=type(exc).__name__)
        return api_response(503, {"message": "The records could not be checked; none was imported"})


def _writer(namespace: str) -> metric_writer.MetricWriter:
    return metric_writer.MetricWriter(namespace)


def _write_all(writer: metric_writer.MetricWriter, admitted: list[Admitted], caller: str) -> dict[str, Any] | None:
    """Write every admitted metric in one write; None once written, else the answer why none was.

    A name another writer took since the checks is refused as CreateMetric refuses it, naming its record.
    """
    namespace = writer.namespace
    for item in admitted:
        create_metric._resolve_ontology_concepts(namespace, item.metric)
    try:
        refused = writer.write_all([item.metric for item in admitted], caller)
    except Exception as exc:
        logger.exception("metric_records_write_failed", namespace=namespace, error=type(exc).__name__)
        return api_response(503, {"message": "The metrics could not be written; none was imported"})
    if not refused:
        return None
    refusals: list[Refusal] = []
    for index, err in refused:
        if index < 0:
            message = "The namespace's metrics changed while the file was written; none was imported, retry"
            return api_response(409, {"code": err.code, "message": message})
        logger.warning("metric_records_write_refused", namespace=namespace, metric=admitted[index].metric.name)
        status, body = main_writer.refusal(err, admitted[index].metric.name, namespace)
        refusals += _record_refusals(index, api_response(status, body))
    return _refused(refusals)


# ── The fragment metrics an Ossie file carries ──────────────────────────


class FragmentRecords:
    """An Ossie file’s fragment metrics (``ossie.FragmentWriter``), written on the import's own catalog.

    Each record is admitted as a metric-record file's records are, and written as a governed fragment metric inside
    the import's one write, so a refusal of that write stores none of them. With ``checking`` (the import's check on
    the caller's view, rolled back) nothing written is announced.
    """

    def __init__(
        self,
        catalog: Catalog,
        namespace: str,
        caller: str,
        checking: bool = False,
        *,
        conflict_exists: Callable[[str, str], bool] | None = None,
        after_commit: Callable[[list[Admitted]], None] | None = None,
    ) -> None:
        """For one import into ``namespace`` by ``caller``, writing on ``catalog``."""
        self._writer = metric_writer.MetricWriter.within(catalog, namespace)
        self._caller, self._checking = caller, checking
        self._conflict_exists, self._after_commit = conflict_exists, after_commit
        self._admitted: list[Admitted] = []

    def write(self, records: list[tuple[str, str]], accept_losses: bool = False) -> list[tuple[str, ModelError]]:
        """Admit every ``(name, record JSON text)``, write the admitted ones, and return the refused ones."""
        admitted, refused = _admitted_records(
            self._writer, records, self._caller, conflict_exists=self._conflict_exists
        )
        if refused and not accept_losses:
            raise refused[0][1]
        _written(self._writer, admitted, self._caller)
        self._admitted = [] if self._checking else admitted
        return refused

    def undo(self) -> None:
        """The import's write was undone, and what ``write`` wrote with it: announce none of it."""
        self._admitted = []

    def finish(self) -> None:
        """The import is written: announce each metric written, as CreateMetric does."""
        if self._after_commit is not None:
            self._after_commit(self._admitted)
        else:
            create_metric.publish(self._writer.namespace, [item.metric for item in self._admitted])
        self._admitted = []


def _admitted_records(
    writer: metric_writer.MetricWriter,
    records: list[tuple[str, str]],
    caller: str,
    *,
    conflict_exists: Callable[[str, str], bool] | None = None,
) -> tuple[list[Admitted], list[tuple[str, ModelError]]]:
    """The records CreateMetric's checks admit, and each refused one by name, in file order."""
    refused: list[tuple[int, str, ModelError]] = []
    readable: list[tuple[int, str, Any]] = []
    for index, (name, text) in enumerate(records):
        try:
            readable.append((index, name, _record_text(name, text)))
        except ModelError as err:
            refused.append((index, name, err))
    while True:  # each pass refuses at least one more record or admits the rest
        outcome = _checked(writer, [record for _, _, record in readable], caller, conflict_exists=conflict_exists)
        refusals = [r for r in outcome if isinstance(r, Refusal)]
        if not refusals:
            break
        failed = _failed(refusals, readable)
        refused += failed
        readable = [r for r in readable if r[0] not in {index for index, _, _ in failed}]
    admitted = [a for a in outcome if isinstance(a, Admitted)]
    return admitted, [(name, err) for _, name, err in sorted(refused, key=lambda r: r[0])]


def _failed(refusals: list[Refusal], readable: list[tuple[int, str, Any]]) -> list[tuple[int, str, ModelError]]:
    """Each refusal of one admission pass, by its record's place in the file and its name.

    A refusal that names no record of the pass refuses the import, as it can't be set aside as one record's loss.
    """
    names = [name for _, name, _ in readable]
    failed = []
    for refusal in refusals:
        index = _record_index(refusal)
        if not 0 <= index < len(readable):
            raise _named_refusal(refusal, names)
        failed.append((readable[index][0], names[index], _named_refusal(refusal, names)))
    return failed


def _checked(
    writer: metric_writer.MetricWriter,
    exact: list[Any],
    caller: str,
    *,
    conflict_exists: Callable[[str, str], bool] | None = None,
) -> list[Admitted] | list[Refusal]:
    """CreateMetric's admission of each record; a check that can't run now is the import's 503."""
    outcome = _admit_all(writer, [_plain(e) for e in exact], exact, caller, conflict_exists=conflict_exists)
    if isinstance(outcome, dict):
        raise ossie.FragmentsNotWritten(str(json.loads(outcome.get("body") or "{}").get("message", "")))
    return outcome


def _record_index(refusal: Refusal) -> int:
    index = refusal.path.split("/")[2] if refusal.path.startswith("/metrics/") else ""
    return int(index) if index.isdigit() else -1


def _written(writer: metric_writer.MetricWriter, admitted: list[Admitted], caller: str) -> None:
    """Write every admitted metric, or raise why not: a name taken meanwhile (400), else a 503."""
    answer = _write_all(writer, admitted, caller)
    if answer is None:
        return
    body = json.loads(answer.get("body") or "{}")
    if int(answer.get("statusCode", 503)) >= 500:
        raise ossie.FragmentsNotWritten(str(body.get("message", "")))
    names = [a.metric.name for a in admitted]
    (first, *_) = [Refusal(**r) for r in body.get("refusals", [])] or [Refusal("", str(body.get("code")), "")]
    raise _named_refusal(first, names)


def _named_refusal(refusal: Refusal, names: list[str]) -> ModelError:
    """A record's refusal, named by its metric's entry instead of its place in a records file.

    ``metrics[0].fragment.memberKey: ...`` reads ``metric:paid_with.fragmentMetric.fragment.memberKey: ...``.
    """
    index = refusal.path.split("/")[2] if refusal.path.startswith("/metrics/") else ""
    name = names[int(index)] if index.isdigit() and int(index) < len(names) else "?"
    located, _, detail = refusal.message.partition(": ")
    place = f"metrics[{index}]"
    if index.isdigit() and detail and (located == place or located.startswith((f"{place}.", f"{place}["))):
        return ModelError(refusal.code, f"metric:{name}.fragmentMetric{located[len(place) :]}: {detail}")
    return ModelError(refusal.code, f"metric:{name}: {detail or refusal.message}")


def _record_text(name: str, text: str) -> Any:
    """The record a fragmentMetric entry holds, read with exact decimals; it must be ``name``'s own."""
    try:
        record = json.loads(text, object_pairs_hook=ossie._no_duplicates, parse_float=Decimal)
    except ValueError as exc:
        raise ModelError(SCHEMA_VALIDATION, f"metric:{name}: fragmentMetric is not one JSON record") from exc
    if not isinstance(record, dict) or record.get("name") != name:
        raise ModelError(SCHEMA_VALIDATION, f"metric:{name}: fragmentMetric is not the record of {name!r}")
    if not isinstance(record.get("fragment"), dict):
        raise ModelError(SCHEMA_VALIDATION, f"metric:{name}: fragmentMetric is not a fragment record")
    unknown = sorted(set(record) - set(_RECORD_FIELDS), key=str)
    if unknown:
        raise ModelError(SCHEMA_VALIDATION, f"metric:{name}: fragmentMetric does not declare {unknown}")
    return record


# ── Handlers ────────────────────────────────────────────────────────────


def _file_text(namespace: str, body: Any, caller: str) -> str | dict[str, Any]:
    """The file the request carries inline or by s3Key, or the 400 that refuses the request."""
    if not isinstance(body, dict):
        return api_response(400, {"message": "Request body is required"})
    content, s3_key = body.get("content"), body.get("s3Key")
    unknown = sorted(set(body) - {"content", "s3Key"})
    if unknown:
        return api_response(400, {"message": f"Unknown request member '{unknown[0]}'"})
    if (content is None) == (s3_key is None):
        return api_response(400, {"message": "Exactly one of 'content' and 's3Key' is required"})
    if s3_key is not None:
        if not is_callers_upload(s3_key, namespace, caller):
            return api_response(400, {"message": IMPORT_S3_KEY_SCOPE_ERROR})
        return _uploaded(namespace, s3_key)
    if not isinstance(content, str) or not content:
        return api_response(400, {"message": "'content' must be a non-empty string"})
    return content


def _uploaded(namespace: str, s3_key: str) -> str | dict[str, Any]:
    """The uploaded file's text, or the answer for an upload that is missing (404) or unreadable (400, 503)."""
    try:
        return _read_from_s3(s3_key)
    except UnreadableUploadError as exc:  # too large, or not UTF-8 text
        return _refused([Refusal("", "unreadable_file", str(exc))])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code", "") in ("NoSuchKey", "404"):
            return api_response(404, {"message": f"no uploaded file at {s3_key}"})
        logger.warning("metric_records_s3_read_failed", namespace=namespace, error=type(exc).__name__)
        return api_response(503, {"message": "the upload could not be read; retry later"})
    except BotoCoreError as exc:  # S3 not reached: a timeout or an endpoint error
        logger.warning("metric_records_s3_read_failed", namespace=namespace, error=type(exc).__name__)
        return api_response(503, {"message": "the upload could not be read; retry later"})


def _warnings(admitted: list[Admitted]) -> list[dict[str, str]]:
    return [
        {
            "object": f"metric:{item.metric.name}",
            "path": str(finding.get("field", "")),
            "reason": "advisory",
            "message": str(finding.get("message", "")),
        }
        for item in admitted
        for finding in item.warnings
    ]


def record_of(metric: MetricDefinition) -> dict[str, Any]:
    """A stored metric as the CreateMetric body that recreates it; an import sets definedBy and effectiveFrom."""
    stored = create_metric._metric_to_dict(metric)
    fragment = fragment_to_dict(metric.fragment)
    if fragment is not None:
        stored["fragment"] = fragment
    return {key: stored[key] for key in _RECORD_FIELDS if key in stored}


_SERIALIZATIONS = {  # as: (file name, content type) when the file goes to S3
    "json": ("metrics.coa-metric-records.json", "application/json"),
    "yaml": ("metrics.coa-metric-records.yaml", "application/yaml"),
}


@dataclass(frozen=True)
class _ExportRequest:
    delivery: str
    serialization: str
    name: str | None


def _export_request(query_params: dict[str, Any]) -> _ExportRequest | dict[str, Any]:
    """The export's query parameters, or the 400 that refuses them; a name is checked as GetMetric checks it."""
    delivery = query_params.get("format", "inline")
    serialization, name = query_params.get("as", "json"), query_params.get("name")
    if delivery not in ("inline", "s3"):
        return api_response(400, {"message": "Invalid format. Must be 'inline' or 's3'."})
    if serialization not in _SERIALIZATIONS:
        return api_response(400, {"message": "Invalid as. Must be 'json' or 'yaml'."})
    name_error = None if name is None else check_metric_name(name)
    if name_error:
        return api_response(400, {"message": name_error})
    return _ExportRequest(delivery, serialization, name)


def _serialized(document: dict[str, Any], serialization: str) -> str:
    if serialization == "yaml":
        return dump_yaml_text(document, sort_keys=True)
    return json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _readable(namespace: str, grant: metric_grant.MetricGrant, name: str | None) -> list[MetricDefinition]:
    """The metrics the file holds; one name reads that metric alone, and a name the grant hides is not read.

    A grant that declares its names scopes the read to them, so a hidden metric's definition is never read. A raw SQL
    metric is read from its metric-store subject, a fragment metric from its governed record.
    """
    if name is None:
        scoped = grant.readable_names
        if scoped == []:
            return []
        subjects = export_osi._get_neptune().get_metrics_bulk(namespace, names=scoped)
        return grant.screen([*subjects, *export_osi._fragments(namespace, scoped)])
    if not is_storable_metric_name(name) or not grant.permits(name):
        return []
    found = export_osi._get_neptune().get_metrics_bulk(namespace, names=[name])
    found += export_osi._fragments(namespace, [name])
    return [m for m in found if m.name == name]


def _report(namespace: str, grant: metric_grant.MetricGrant, request: _ExportRequest, readable: list[Any]) -> dict:
    """Beside the file: the namespace's objects it doesn't hold, and how many the grant hides.

    A one-metric file reports only a governed copy of that name it cannot carry.
    """
    carried = {f"metric:{m.name}" for m in readable}
    return export_report.read_or_unknown(namespace, grant).metric_store_report(carried, scoped=request.name is not None)


def export_handler(
    event: dict[str, Any], context: Any, *, grant: metric_grant.MetricGrant | None = None
) -> dict[str, Any]:
    """ExportMetrics with documentFormat=metric-records."""
    namespace = (event.get("pathParameters") or {}).get("namespaceId", "")
    request = _export_request(event.get("queryStringParameters") or {})
    if not isinstance(request, _ExportRequest):
        return request
    if grant is None:
        try:
            grant = metric_grant.for_caller(event, namespace, "ExportMetrics")
        except metric_grant.GrantRefusedError as refused:
            return refused.response
    try:
        readable = _readable(namespace, grant, request.name)
        report = _report(namespace, grant, request, readable)
    except Exception as exc:
        logger.exception("metric_records_read_failed", namespace=namespace, error=str(exc))
        return api_response(503, {"message": "The metrics could not be read"})
    if request.name is not None and not readable:
        return api_response(404, {"message": "Metric not found in namespace"})
    shown = export_osi.shown_to(event, grant, sorted(readable, key=lambda m: m.name))
    document = {"format": FILE_FORMAT, "metrics": [record_of(m) for m in shown]}
    text = _serialized(document, request.serialization)
    logger.info("metric_records_exported", namespace=namespace, exported=len(readable), withheld=report["withheld"])
    if request.delivery == "s3":
        delivered = export_osi._write_to_s3(namespace, text, *_SERIALIZATIONS[request.serialization])
        if delivered is None:
            return api_response(500, {"message": "Failed to write export to S3"})
        return api_response(200, {**delivered, **report})
    return api_response(200, {"content": text, **report})

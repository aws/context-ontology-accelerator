# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Create Metric Lambda handler.

POST /namespaces/{namespaceId}/metrics → 201 Created

Flow:
1. Parse and validate request body (via Smithy-generated Pydantic model)
2. Validate dialect values against SqlDialect enum
3. Write through the one writer (``metric_writer``): a governed envelope, plus main's metric-store
   subject as its projection for a raw SQL metric
4. Emit the EventBridge event (coa.metric.published, action=CREATE), then embed in OpenSearch for Tier 0
   routing, both best-effort and within the publish deadline (``coa_metrics.publication``)
5. Return 201 with metric definition + any soft warnings
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog
from coa_common.definition_refusal import DefinitionRefused, Located, pointer
from coa_common.fragment_contract import (
    FragmentSpec,
    body_shape_error,
    located_exact_numbers,
    located_refusals,
    unread_numbers,
)
from coa_common.governed_model.refusals import ModelError
from coa_common.idempotency import idempotent
from coa_common.logging import setup_logging
from coa_common.response import api_response, get_caller_identity
from coa_control_plane_server.models.create_metric_request_content import (
    CreateMetricRequestContent,
)
from coa_control_plane_server.models.update_metric_request_content import UpdateMetricRequestContent
from pydantic import BaseModel

from coa_metrics import metric_grant, metric_reader, publication
from coa_metrics.api import main_writer
from coa_metrics.api.contract import check_metric_label, normalize_label_member
from coa_metrics.api.definition_refusals import refusal_response, validate_request
from coa_metrics.api.fragment_mapping import fragment_from_request, fragment_to_dict
from coa_metrics.api.schema_visibility import SchemaVisibility, withhold_metric_schema
from coa_metrics.api.validation_errors import EXPRESSION_SHAPE_HINT
from coa_metrics.constants import VALID_SQL_DIALECTS, invalid_dialect_message
from coa_metrics.lookups import LOOKUP_NOT_PROVIDED, DataSourceLookup, LookupArgument
from coa_metrics.metric_reader import main_shape as _metric_to_dict
from coa_metrics.neptune_client import (
    MetricAiContext,
    MetricDefinition,
    MetricDialect,
    MetricNeptuneClient,
)
from coa_metrics.opensearch_client import MetricOpenSearchClient
from coa_metrics.publication import eventbridge_client as _get_eventbridge
from coa_metrics.source_status import (
    SourceValidationUnavailableError,
    build_validation_lookup,
    check_source_approved,
    check_source_table_exists,
)
from coa_metrics.validator import (
    BLOCKING_CHECKS,
    check_data_modifying,
    check_select_shape,
    check_tier1_execution_shape,
)

if TYPE_CHECKING:
    from coa_metrics.api.metric_writer import MetricWriter

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_neptune: MetricNeptuneClient | None = None
_opensearch: MetricOpenSearchClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def _get_opensearch() -> MetricOpenSearchClient:
    global _opensearch  # noqa: PLW0603
    if _opensearch is None:
        _opensearch = MetricOpenSearchClient()
    return _opensearch


# ── Handler ─────────────────────────────────────────────────────────────


@metric_grant.guarded("CreateMetric")
@idempotent(operation="CreateMetric", replay_context=metric_grant.replay_context)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for POST /namespaces/{ns}/metrics.

    Retry-safe when the body carries a ``clientToken``: the token is validated,
    removed from the body, and used to replay the original response for a
    retried request (see ``coa_common.idempotency``).
    """
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    caller = get_caller_identity(event)
    logger.info("create_metric", namespace=namespace, caller=caller)

    body, rejection = parse_json_body(event)
    if rejection is not None:
        return rejection

    admitted = admit_metric(namespace, body, exact_body(event.get("body")), caller)
    if not isinstance(admitted, Admitted):
        return admitted
    metric = admitted.metric

    _resolve_ontology_concepts(namespace, metric)

    try:
        writer = _writer(namespace)
        writer.create(metric, caller)
    except ModelError as error:  # e.g. another writer took the name since the checks: nothing written or announced
        return api_response(*main_writer.refusal(error, metric.name, namespace))
    except main_writer.WriterUnavailableError:
        return api_response(503, {"message": "The metric catalog is unavailable; retry later"})
    except Exception as exc:
        logger.exception("neptune_write_failed", error=str(exc))
        return api_response(500, {"message": "Internal server error"})

    _publish(namespace, metric)
    return metric_response(201, metric, admitted.warnings, writer=writer)


@dataclass(frozen=True)
class Admitted:
    """A create body that passed every check: the metric to write and its advisory warnings."""

    metric: MetricDefinition
    warnings: list[dict[str, str]]


def _writer(namespace: str) -> MetricWriter:
    return main_writer.for_namespace(namespace)


def admit_metric(
    namespace: str, body: Any, exact: Any, caller: str, *, conflict_exists: Callable[[str, str], bool] | None = None
) -> Admitted | dict[str, Any]:
    """Every check CreateMetric makes before it writes: the admitted metric, or the refusal response.

    ``exact`` is the same body read with exact decimals (``exact_body``). A name a governed metric holds is refused
    by the write itself (one name per namespace, across kinds).
    """
    prepared = prepare_metric(body, exact, caller)
    if isinstance(prepared, dict):
        return prepared
    request, metric, ignored = prepared

    data_source_lookup, rejection = _enforce_source(namespace, metric)
    if rejection is not None:
        return rejection

    # Check for conflicts (metric already exists)
    held = (
        _get_neptune().get_metric(namespace, metric.name) is not None
        if conflict_exists is None
        else conflict_exists(namespace, metric.name)
    )
    if held:
        return api_response(409, {"message": f"Metric '{metric.name}' already exists in namespace '{namespace}'"})

    # Validation findings. Only the SQL syntax + shape checks (1/1b) gate
    # onboarding: the serve-time SQL firewall enforces the same SELECT-only rule,
    # so a metric that fails them would be persisted only to fail at query time.
    # Block by check name (BLOCKING_CHECKS), not severity — the
    # metadata checks (2-6) can also be ERROR-severity (e.g. table_reference on
    # provable absence) but have their own dedicated gate (check_source_table_exists
    # in _enforce_source) and must stay non-blocking here.
    # Note _validate_soft surfaces the check name under the "field" key.
    findings = _validate_soft(request, namespace, data_source_lookup=data_source_lookup)
    blocking, warnings = split_blocking_findings(findings)
    if blocking:
        return api_response(400, {"message": blocking[0]["message"], "errors": blocking})
    return Admitted(
        metric, [*warnings, *([EXPRESSION_IGNORED] if ignored else []), *unread_number_notes(metric.fragment)]
    )


def prepare_metric(
    body: Any, exact: Any, caller: str
) -> tuple[CreateMetricRequestContent, MetricDefinition, bool] | dict[str, Any]:
    """CreateMetric's lookup-free checks, shared with malformed metric-record admission."""
    exact_error = exact_fragment_refusal(exact)
    if exact_error:
        return refusal_response(exact_error)

    # Validate via Smithy-generated Pydantic model. The label is NFC-normalized
    # first so its length is counted the way it is stored.
    normalize_label_member(body)
    request = validate_request(body, CreateMetricRequestContent)
    if not isinstance(request, CreateMetricRequestContent):
        return request
    label_error = check_metric_label(request.label)
    if label_error:
        return api_response(400, {"message": label_error})
    request, ignored = fragment_wins(request)

    try:
        metric = build_metric_definition(request, request.name, caller)
    except ValueError as exc:
        return refusal_response(exc)

    return request, metric, ignored


# ── Request stages ──────────────────────────────────────────────────────


def parse_json_body(event: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
    """The event's parsed JSON body, or the 400 response that rejects it as invalid or missing."""
    try:
        body = json.loads(event.get("body") or "null")
    except (ValueError, TypeError, RecursionError):  # a decode error, too many digits, too deep
        return None, api_response(400, {"message": "Invalid JSON in request body"})

    if body is None:
        return None, api_response(400, {"message": "Request body is required"})
    return body, None


def _enforce_source(namespace: str, metric: MetricDefinition) -> tuple[DataSourceLookup | None, dict[str, Any] | None]:
    """Enforce an APPROVED source and an existing sourceTable — hard 400s, matching the UI's filter.

    The UI only offers APPROVED/COMPLETED sources and catalog tables; the API must not be a
    bypass. Returns the catalog lookup built for the table check (reused by soft validation)
    and the 400/503 response when the source is refused or cannot be validated.
    """
    data_source_lookup = None
    try:
        source_error = check_source_approved(namespace, metric.data_source_id)
        if source_error is None:
            data_source_lookup = build_validation_lookup(namespace)
            source_error = check_source_table_exists(
                namespace,
                metric.data_source_id,
                metric.source_table,
                data_source_lookup=data_source_lookup,
            )
    except SourceValidationUnavailableError as exc:
        logger.error("source_validation_unavailable", namespace=namespace, error=str(exc))
        return data_source_lookup, api_response(
            503, {"message": "Data source validation is unavailable — try again later"}
        )
    if source_error:
        return data_source_lookup, api_response(400, {"message": source_error})
    return data_source_lookup, None


def split_blocking_findings(
    findings: list[dict[str, str]],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Split soft-validation findings into blocking errors (BLOCKING_CHECKS) and advisory warnings."""
    blocking = [f for f in findings if f.get("field") in BLOCKING_CHECKS]
    warnings = [f for f in findings if f.get("field") not in BLOCKING_CHECKS]
    return blocking, warnings


def _resolve_ontology_concepts(namespace: str, metric: MetricDefinition) -> None:
    """Resolve ontology concept names to full URIs in place (best-effort)."""
    if metric.ontology_concepts:
        try:
            metric.ontology_concepts = _get_neptune().resolve_class_uris(namespace, metric.ontology_concepts)
        except Exception as exc:
            logger.warning("ontology_concept_resolution_failed", error=str(exc))


def _publish(namespace: str, metric: MetricDefinition) -> None:
    """Announce the written metric (CREATE), then embed it in OpenSearch, within one publish deadline."""
    publish(namespace, [metric])


def publish(namespace: str, metrics: Sequence[MetricDefinition]) -> list[str]:
    """Announce the written metrics (CREATE), then embed them, within one publish deadline; the names not embedded."""
    until = publication.deadline()
    events = [_event(namespace, m, "CREATE") for m in metrics]
    publication.announce(_get_eventbridge(), namespace, events, until)
    return _get_opensearch().embed_metrics(namespace, metrics, until)


def _event(namespace: str, metric: MetricDefinition, action: str) -> dict[str, Any]:
    detail = {"dataSourceId": metric.data_source_id, "sourceTable": metric.source_table}
    return publication.event_entry(namespace, action, metric.name, **detail)


def metric_response(
    status: int,
    metric: MetricDefinition,
    warnings: list[dict[str, str]],
    visibility: SchemaVisibility | None = None,
    *,
    writer: MetricWriter,
) -> dict[str, Any]:
    """The written metric's response, plus any soft warnings.

    A raw SQL metric answers main's shape (``metric``); any other kind (a fragment metric) answers ``model``, the
    ``Metric`` a read answers in ``model``, since main's shape can't hold its body.
    With ``visibility``, the definition is withheld as a read would withhold it: an update returns stored fields the
    caller did not send (kept concepts, a kept fragment), so it must not show what the caller may not read.
    """
    model = writer.model(metric.name) if metric.fragment is not None else None
    response_body: dict[str, Any]
    if model is not None:
        response_body = {"model": model if visibility is None else metric_reader.withhold(model, visibility)}
    else:
        body = _metric_to_dict(metric)
        response_body = {"metric": body if visibility is None else withhold_metric_schema(body, visibility)}
    if warnings:
        response_body["warnings"] = warnings

    return api_response(status, response_body)


def _validate_soft(
    request: CreateMetricRequestContent | UpdateMetricRequestContent,
    namespace: str,
    *,
    data_source_lookup: LookupArgument = LOOKUP_NOT_PROVIDED,
) -> list[dict[str, str]]:
    """Run soft validation — delegates to shared module."""
    from coa_metrics.validate_soft import validate_soft

    metric_body = validator_body(request)
    if data_source_lookup is LOOKUP_NOT_PROVIDED:
        return validate_soft(metric_body, namespace)
    return validate_soft(metric_body, namespace, data_source_lookup=data_source_lookup)


def exact_body(raw_body: str | None) -> Any:
    """The request body read with exact decimals, or None when it is not JSON."""
    try:
        return json.loads(raw_body or "null", parse_float=Decimal)
    except (ValueError, TypeError, RecursionError):  # a decode error, too many digits, too deep
        return None


def exact_fragment_error(raw_body: str | None) -> DefinitionRefused | None:
    """Refuse what the generated model would lose, read from the exact body text."""
    return exact_fragment_refusal(exact_body(raw_body))


def exact_fragment_refusal(exact: Any) -> DefinitionRefused | None:
    """Refuse what the generated model would lose, read from the body with exact decimals.

    Bounds that the Smithy Double would round, and explicit-null defaults that the model
    cannot tell apart from omitted ones.
    """
    if not isinstance(exact, dict):
        return None
    refusals = located_exact_numbers(exact.get("fragment"))
    return DefinitionRefused(refusals) if refusals else None


def validator_body(request: Any) -> dict[str, Any]:
    """The camelCase body the validator reads, from a create/update/validate request.

    Carries the fragment too: a fragment metric must be validated AS a fragment, or the
    validator sees "neither expression nor fragment" and the fragment's checks never run.
    """
    body: dict[str, Any] = {
        "dataSourceId": request.data_source_id,
        "sourceTable": request.source_table,
        "ontologyConcepts": request.ontology_concepts or [],
    }
    if request.expression:
        body["expression"] = {
            "dialects": [{"dialect": d.dialect, "expression": d.expression} for d in request.expression.dialects]
        }
    if request.fragment is not None:
        body["fragment"] = request.fragment.model_dump(by_alias=True, exclude_none=True, mode="json")
    return body


# ── Helpers ─────────────────────────────────────────────────────────────


def unread_number_notes(fragment: FragmentSpec | None) -> list[dict[str, str]]:
    """A warning for each NUMBER value of ``fragment`` the compilers can't read: kept as written, it sets nothing."""
    return [
        {
            "field": "unread_number",
            "message": f"Parameter {name!r} {place} {value!r} is not a plain ASCII number, so it sets nothing; it was "
            "stored as written",
            "severity": "WARNING",
        }
        for name, place, value in (unread_numbers(fragment) if fragment is not None else [])
    ]


EXPRESSION_IGNORED = {
    "field": "expression_ignored",
    "message": (
        "The expression sent beside the fragment was ignored: the fragment defines the metric. Send the fragment "
        "alone, or the expression alone for a raw SQL metric."
    ),
    "severity": "WARNING",
}


def fragment_wins[RequestT: BaseModel](request: RequestT) -> tuple[RequestT, bool]:
    """The body without any expression beside its fragment, and whether one was dropped (``EXPRESSION_IGNORED``)."""
    expression = getattr(request, "expression", None)
    if getattr(request, "fragment", None) is None or expression is None or not expression.dialects:
        return request, False
    return request.model_copy(update={"expression": None}), True


def definition_body(
    request: CreateMetricRequestContent | UpdateMetricRequestContent,
    stored: FragmentSpec | None = None,
) -> tuple[list[MetricDialect], FragmentSpec | None]:
    """Validate and convert the body a create or update carries: its dialects or fragment.

    Performs the SqlDialect validation the generated model doesn't enforce (dialect is a
    constrained string, not an enum, in codegen). Raises ValueError (→ 400). ``stored`` is the
    fragment an update replaces: an identifier sent exactly as stored there is kept as stored.
    """
    require_expression_or_fragment(request.expression, request.fragment)
    _require_valid_fragment(request.fragment, stored)
    dialects = []
    for i, d in enumerate(request.expression.dialects if request.expression else []):
        at = pointer("/expression/dialects", i)
        dialect_name = d.dialect.upper()
        if dialect_name not in VALID_SQL_DIALECTS:
            raise _refused(
                "not_in_enum", pointer(at, "dialect"), "metric.expression.dialect", invalid_dialect_message(d.dialect)
            )
        # Persistence must not depend on best-effort advisory validation.
        # validate_soft includes catalog/ontology lookups and intentionally
        # fails open when those are unavailable; enforce the pure SQL
        # invariants here so an executable-shape error cannot be discarded
        # together with an unrelated lookup failure.
        dml_error = check_data_modifying(d.expression, dialect_name)
        if dml_error:
            raise _refused("unsupported_syntax", pointer(at, "expression"), "metric.expression.read-only", dml_error)
        shape_error = check_select_shape(d.expression, dialect_name)
        if shape_error:
            raise _refused(
                "unsupported_syntax", pointer(at, "expression"), "metric.expression.select-shape", shape_error
            )
        dialects.append(MetricDialect(dialect=dialect_name, expression=d.expression))
    if dialects:  # a fragment metric has no SQL statement for Tier 1 to execute
        tier1_error = check_tier1_execution_shape(
            [{"dialect": d.dialect, "expression": d.expression} for d in dialects]
        )
        if tier1_error:
            raise ValueError(tier1_error)
    return dialects, fragment_from_request(request.fragment)


def ai_context_from_request(ai_context: Any) -> MetricAiContext | None:
    """The request's aiContext as the storage dataclass (None when absent)."""
    if not ai_context:
        return None
    return MetricAiContext(
        synonyms=ai_context.synonyms or [],
        instructions=ai_context.instructions or "",
        examples=ai_context.examples or [],
    )


def build_metric_definition(
    request: CreateMetricRequestContent | UpdateMetricRequestContent,
    name: str,
    caller: str,
    existing: MetricDefinition | None = None,
) -> MetricDefinition:
    """Keep the original effective date and any ontology concepts omitted from a replacement."""
    dialects, fragment = definition_body(request, stored=existing.fragment if existing else None)
    concepts = (
        existing.ontology_concepts if existing and request.ontology_concepts is None else request.ontology_concepts
    )

    return MetricDefinition(
        name=name,
        description=request.description,
        expression_dialects=dialects,
        data_source_id=request.data_source_id,
        source_table=request.source_table,
        default_time_grain=request.default_time_grain.value if request.default_time_grain else None,
        unit=request.unit,
        return_type=request.return_type,
        ai_context=ai_context_from_request(request.ai_context),
        ontology_concepts=list(concepts or []),
        defined_by=caller,
        effective_from=(existing.effective_from if existing else None) or datetime.now(UTC).strftime("%Y-%m-%d"),
        fragment=fragment,
        label=request.label,
    )


def require_expression_or_fragment(expression: Any, fragment: Any) -> None:
    """A metric is EITHER a full-statement expression OR a typed fragment, never both or neither.

    "Has an expression" means a non-empty ``dialects`` list — an ``expression`` wrapper with
    an empty ``dialects`` is NOT an expression. This matches the validator's ``bool(dialects)``
    rule so validate and create agree (an ``{"expression":{"dialects":[]},"fragment":…}`` body
    is a fragment to both, not "both" to one and "fragment" to the other).

    The "neither" case is most often a flat top-level ``dialects`` array (the ``expression``
    wrapper omitted), so carry the nested-shape hint.
    """
    has_expression = expression is not None and bool(expression.dialects)
    error = body_shape_error(has_expression, fragment is not None)
    if error is not None:
        # "Neither" is most often a flat top-level `dialects` array — carry the shape hint.
        message = error if has_expression else f"{error} {EXPRESSION_SHAPE_HINT}"
        raise _refused("schema_validation", "", "metric.body-shape", message)


def _require_valid_fragment(fragment: Any, stored: FragmentSpec | None = None) -> None:
    """Reject a structurally-broken fragment on write, rather than persisting it.

    Catches an undeclared-param filter, bad numeric bounds, an enum without
    allowedValues, a SUM/AVG/MIN/MAX measure without a column, and a filter with
    neither param nor value — the checks the composer would otherwise refuse at serve.

    An identifier an update sends exactly as the ``stored`` fragment holds it is not refused: an earlier release
    stored identifiers with a trailing newline, and keeping one unchanged must not turn every edit into a 400.
    """
    if fragment is None:
        return
    sent = {"fragment": fragment.model_dump(by_alias=True, exclude_none=True, mode="json")}
    refusals = located_refusals(sent["fragment"])
    if stored is not None:
        kept = {"fragment": fragment_to_dict(stored)}
        refusals = [r for r in refusals if not _kept_as_stored(r, sent, kept)]
    if refusals:
        raise DefinitionRefused(refusals)


def _kept_as_stored(refusal: Located, sent: dict[str, Any], stored: dict[str, Any]) -> bool:
    """Whether ``refusal`` refuses an identifier the request sends exactly as it is stored."""
    if refusal.rule != "fragment.identifier":
        return False
    value = _at(sent, refusal.path)
    return value is not None and value == _at(stored, refusal.path)


def _at(document: Any, path: str) -> Any:
    """The value an RFC 6901 pointer names in ``document``, or None when it names nothing."""
    value = document
    for token in path.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value.get(token)
        elif isinstance(value, list) and token.isdigit() and int(token) < len(value):
            value = value[int(token)]
        else:
            return None
    return value


def _refused(code: str, path: str, rule: str, message: str) -> DefinitionRefused:
    return DefinitionRefused([Located(code, path, rule, message)])

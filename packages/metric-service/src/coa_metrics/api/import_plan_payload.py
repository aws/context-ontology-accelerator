# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Canonical, immutable S3 payload for one async import offset plan."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from typing import Any

from coa_common.fragment_contract import FragmentSpec, body_shape_error, structural_errors

from coa_metrics.api.contract import check_metric_label
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.neptune_client import IRI_PREFIXES, MetricAiContext, MetricDefinition, MetricDialect

# Schema versions are cumulative. v3 adds the definition's ``label`` to v2, and
# v4 adds a fragment metric's ``fragment`` body to v3. A plan is written at the
# lowest version that can hold it: v2 (byte-identical to what a pre-label worker
# writes) when no metric in the offset has a label or a fragment, v3 when one has
# a label and none has a fragment, v4 when one has a fragment, labelled or not.
# In v4 every definition carries ``label`` (null when unset) and only a fragment
# metric carries ``fragment``, so a SQL metric keeps v3's exact keys. This worker
# reads all three, so jobs planned before a deploy finish after it. A ``fragment``
# of null is accepted in any version: plans written earlier on the fragment line
# carried it on every definition.
#
# v5 adds an UPDATE entry's ``expectedDigest``: the digest of the stored metric the
# plan read (``definition_digest``). The worker writes the entry only while the stored
# metric still has that digest or already is the planned definition, so a replayed
# chunk keeps an edit made after its first apply. A plan is written as v5 only when an
# UPDATE entry carries a digest; every other plan keeps its v2, v3 or v4 bytes, and an
# older plan still applies with no check. A v5 entry has an ``expectedDigest`` key
# (null unless it is a guarded UPDATE); a v2 to v4 entry never has one.
#
# v5 reaches far more plans than v3 and v4: any import that overwrites a metric whose
# stored definition can be digested writes one. A worker without v5 refuses such a
# plan the same way it refuses v3 and v4 (see below), so a rollback, or an older worker
# that picks up a retried offset during a deploy, fails those offsets until a worker
# that reads v5 is back. Deploy this worker before any job writes a v5 plan.
#
# After a rollback, a pre-label worker rejects a v3 plan ("unsupported offset
# plan payload schema version 3"), so only imports that carry labels are
# affected. The error propagates out of the handler: SQS retries the offset up
# to the queue's maxReceiveCount, import_dlq_handler redrives it once, and on
# the second exhaustion the job is marked FAILED with the generic
# recovery-exhausted error. By the queue settings that is roughly three hours
# (computed from the configuration, not measured); rolling forward again within
# that window lets the job finish. Offsets the job had not planned yet are
# planned by the old worker, which has no label field, so those metrics are
# imported without their labels. A worker without fragment metrics refuses a v4
# plan by version in the same way, before applying any of it.
_PLAN_SCHEMA_VERSION = 5
_PLAN_SCHEMA_VERSION_WITH_FRAGMENTS = 4
_PLAN_SCHEMA_VERSION_WITHOUT_FRAGMENTS = 3
_PLAN_SCHEMA_VERSION_WITHOUT_LABELS = 2
_READABLE_PLAN_SCHEMA_VERSIONS = frozenset({2, 3, 4, 5})
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")
_DEFINITION_KEYS_V2 = frozenset(
    {
        "name",
        "description",
        "expressionDialects",
        "dataSourceId",
        "sourceTable",
        "defaultTimeGrain",
        "unit",
        "returnType",
        "aiContext",
        "ontologyConcepts",
        "definedBy",
        "effectiveFrom",
    }
)
_DEFINITION_KEYS_V3 = _DEFINITION_KEYS_V2 | {"label"}


@dataclass(frozen=True)
class PlannedMetric:
    """One source metric's exact normalized payload and durable logical outcome."""

    source_index: int
    name: str
    disposition: MetricDisposition
    definition: MetricDefinition | None = None
    warning: str | None = None
    error: str | None = None
    expected_digest: str | None = None
    """UPDATE only: ``definition_digest`` of the stored metric the plan read; None applies the write unchecked."""

    def __post_init__(self) -> None:
        """Validate disposition-specific payload invariants."""
        if isinstance(self.source_index, bool) or not isinstance(self.source_index, int) or self.source_index < 0:
            raise ValueError("planned metric source_index must be a non-negative integer")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("planned metric name must be a non-empty string")
        if not isinstance(self.disposition, MetricDisposition):
            raise ValueError("planned metric disposition must be a MetricDisposition")

        if self.expected_digest is not None:
            if self.disposition != MetricDisposition.UPDATE:
                raise ValueError("only an UPDATE planned metric may contain an expected digest")
            if not isinstance(self.expected_digest, str) or not _DIGEST_PATTERN.fullmatch(self.expected_digest):
                raise ValueError("planned metric expected digest must be 64 lowercase hex characters")

        if self.disposition == MetricDisposition.ERROR:
            if self.definition is not None:
                raise ValueError("ERROR planned metric must not contain a definition")
            if not isinstance(self.error, str) or not self.error.strip():
                raise ValueError("ERROR planned metric requires a non-empty error")
            if self.warning is not None:
                raise ValueError("ERROR planned metric must not contain a warning")
            return

        if not isinstance(self.definition, MetricDefinition):
            raise ValueError(f"{self.disposition.value} planned metric requires a MetricDefinition")
        _validate_metric_definition(self.definition)
        if self.definition.name != self.name:
            raise ValueError("planned metric name must match its definition name")
        if self.error is not None:
            raise ValueError(f"{self.disposition.value} planned metric must not contain an error")

        if self.disposition == MetricDisposition.CREATE:
            if self.warning is not None:
                raise ValueError("CREATE planned metric must not contain a warning")
            return

        if not isinstance(self.warning, str) or not self.warning.strip():
            raise ValueError("UPDATE planned metric requires a non-empty warning")


@dataclass(frozen=True)
class OffsetPlanPayload:
    """Exact normalized definitions and logical outcomes for one import offset."""

    offset: int
    entries: tuple[PlannedMetric, ...]

    def __post_init__(self) -> None:
        """Require a non-empty contiguous source range."""
        if isinstance(self.offset, bool) or not isinstance(self.offset, int) or self.offset < 0:
            raise ValueError("offset plan payload offset must be a non-negative integer")
        if not isinstance(self.entries, tuple) or not self.entries:
            raise ValueError("offset plan payload entries must be a non-empty tuple")
        for index, entry in enumerate(self.entries):
            if not isinstance(entry, PlannedMetric):
                raise ValueError("offset plan payload entries must contain only PlannedMetric values")
            expected_source_index = self.offset + index
            if entry.source_index != expected_source_index:
                raise ValueError(
                    f"offset plan payload entry {index} has source index {entry.source_index}, "
                    f"expected {expected_source_index}"
                )


def canonical_plan_payload_bytes(plan: OffsetPlanPayload) -> bytes:
    """Return the plan as deterministic UTF-8 JSON bytes at the lowest schema version that holds it (2, 3, 4 or 5)."""
    if not isinstance(plan, OffsetPlanPayload):
        raise ValueError("plan must be an OffsetPlanPayload")
    has_digest = any(entry.expected_digest is not None for entry in plan.entries)
    has_fragment = any(entry.definition is not None and entry.definition.fragment for entry in plan.entries)
    has_label = any(entry.definition is not None and entry.definition.label is not None for entry in plan.entries)
    if has_digest:
        schema_version = _PLAN_SCHEMA_VERSION
    elif has_fragment:
        schema_version = _PLAN_SCHEMA_VERSION_WITH_FRAGMENTS
    elif has_label:
        schema_version = _PLAN_SCHEMA_VERSION_WITHOUT_FRAGMENTS
    else:
        schema_version = _PLAN_SCHEMA_VERSION_WITHOUT_LABELS
    with_label = schema_version >= _PLAN_SCHEMA_VERSION_WITHOUT_FRAGMENTS
    value = {
        "schemaVersion": schema_version,
        "offset": plan.offset,
        "entries": [_serialize_entry(entry, with_label=with_label, with_digest=has_digest) for entry in plan.entries],
    }
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def parse_plan_payload(data: bytes) -> OffsetPlanPayload:
    """Strictly parse canonical-plan JSON without accepting duplicate or unknown fields."""
    if not isinstance(data, bytes) or not data:
        raise ValueError("offset plan payload must be non-empty bytes")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_mapping_without_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("offset plan payload must be valid UTF-8 JSON") from exc

    root = _exact_mapping(raw, {"schemaVersion", "offset", "entries"}, "offset plan payload")
    schema_version = _integer(root["schemaVersion"], "offset plan payload schemaVersion")
    if schema_version not in _READABLE_PLAN_SCHEMA_VERSIONS:
        raise ValueError(f"unsupported offset plan payload schema version {schema_version}")
    offset = _non_negative_integer(root["offset"], "offset plan payload offset")
    raw_entries = root["entries"]
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("offset plan payload entries must be a non-empty list")

    entries = tuple(_parse_entry(raw_entry, index, schema_version) for index, raw_entry in enumerate(raw_entries))
    return OffsetPlanPayload(offset=offset, entries=entries)


def plan_payload_sha256(data: bytes) -> str:
    """Return the lowercase SHA-256 digest for canonical payload bytes."""
    if not isinstance(data, bytes):
        raise ValueError("payload digest input must be bytes")
    return hashlib.sha256(data).hexdigest()


def _serialize_entry(entry: PlannedMetric, *, with_label: bool, with_digest: bool) -> dict[str, Any]:
    serialized = {
        "sourceIndex": entry.source_index,
        "name": entry.name,
        "disposition": entry.disposition.value,
        "definition": (
            _serialize_definition(entry.definition, with_label=with_label) if entry.definition is not None else None
        ),
        "warning": entry.warning,
        "error": entry.error,
    }
    if with_digest:
        serialized["expectedDigest"] = entry.expected_digest
    return serialized


def definition_digest(definition: MetricDefinition) -> str:
    """The SHA-256 of a definition's canonical JSON: what a plan pins about a stored metric and what a write leaves.

    The metric store does not give back exactly what it was given: it drops an empty optional text and a concept
    that is not an IRI, keeps one triple per distinct concept, and returns concepts in no fixed
    order. The digest is taken over the form the store keeps, so the planned definition and the stored
    metric it becomes have the same digest.
    """
    kept = replace(
        definition,
        default_time_grain=definition.default_time_grain or None,
        unit=definition.unit or None,
        return_type=definition.return_type or None,
        defined_by=definition.defined_by or None,
        effective_from=definition.effective_from or None,
        label=definition.label or None,
        ontology_concepts=sorted({c for c in definition.ontology_concepts if c.startswith(IRI_PREFIXES)}),
    )
    canonical = _serialize_definition(kept, with_label=True)
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()


def _serialize_definition(definition: MetricDefinition, *, with_label: bool) -> dict[str, Any]:
    _validate_metric_definition(definition)
    ai_context = None
    if definition.ai_context is not None:
        ai_context = {
            "synonyms": list(definition.ai_context.synonyms),
            "instructions": definition.ai_context.instructions,
            "examples": list(definition.ai_context.examples),
        }
    serialized: dict[str, Any] = {
        "name": definition.name,
        "description": definition.description,
        "expressionDialects": [
            {"dialect": dialect.dialect, "expression": dialect.expression} for dialect in definition.expression_dialects
        ],
        "dataSourceId": definition.data_source_id,
        "sourceTable": definition.source_table,
        "defaultTimeGrain": definition.default_time_grain,
        "unit": definition.unit,
        "returnType": definition.return_type,
        "aiContext": ai_context,
        "ontologyConcepts": list(definition.ontology_concepts),
        "definedBy": definition.defined_by,
        "effectiveFrom": definition.effective_from,
    }
    if with_label:
        serialized["label"] = definition.label
    if definition.fragment:
        # Only on a fragment metric (a v4 or v5 plan), so a SQL metric's definition keeps v2's or v3's exact keys.
        serialized["fragment"] = definition.fragment.to_dict()
    return serialized


def _parse_entry(value: object, index: int, schema_version: int) -> PlannedMetric:
    keys = {"sourceIndex", "name", "disposition", "definition", "warning", "error"}
    if schema_version >= _PLAN_SCHEMA_VERSION:
        keys = keys | {"expectedDigest"}
    entry = _exact_mapping(value, keys, f"offset plan payload entry {index}")
    source_index = _non_negative_integer(entry["sourceIndex"], f"offset plan payload entry {index} sourceIndex")
    name = _string(entry["name"], f"offset plan payload entry {index} name", non_empty=True)
    raw_disposition = _string(
        entry["disposition"],
        f"offset plan payload entry {index} disposition",
        non_empty=True,
    )
    try:
        disposition = MetricDisposition(raw_disposition)
    except ValueError as exc:
        raise ValueError(f"offset plan payload entry {index} has unknown disposition {raw_disposition!r}") from exc

    raw_definition = entry["definition"]
    definition = None if raw_definition is None else _parse_definition(raw_definition, index, schema_version)
    warning = _optional_string(entry["warning"], f"offset plan payload entry {index} warning")
    error = _optional_string(entry["error"], f"offset plan payload entry {index} error")
    expected_digest = _optional_string(entry.get("expectedDigest"), f"offset plan payload entry {index} expectedDigest")
    try:
        return PlannedMetric(
            source_index=source_index,
            name=name,
            disposition=disposition,
            definition=definition,
            warning=warning,
            error=error,
            expected_digest=expected_digest,
        )
    except ValueError as exc:
        raise ValueError(f"offset plan payload entry {index} is invalid: {exc}") from exc


def _parse_definition(value: object, entry_index: int, schema_version: int) -> MetricDefinition:
    description = f"offset plan payload entry {entry_index} definition"
    raw_fragment = value.get("fragment") if isinstance(value, Mapping) else None
    if isinstance(value, Mapping) and "fragment" in value:
        value = {k: v for k, v in value.items() if k != "fragment"}
    if raw_fragment is not None and schema_version < _PLAN_SCHEMA_VERSION_WITH_FRAGMENTS:
        raise ValueError(f"{description} fragment needs schema version {_PLAN_SCHEMA_VERSION_WITH_FRAGMENTS}")
    keys = _DEFINITION_KEYS_V2 if schema_version == _PLAN_SCHEMA_VERSION_WITHOUT_LABELS else _DEFINITION_KEYS_V3
    definition = _exact_mapping(value, keys, description)

    fragment = None
    if raw_fragment is not None:
        if not isinstance(raw_fragment, Mapping):
            raise ValueError(f"{description} fragment must be an object")
        fragment = FragmentSpec.from_dict(dict(raw_fragment))
        errors = structural_errors(fragment_to_dict(fragment) or {})  # from_dict reads leniently; this is a write
        if errors:
            raise ValueError(f"{description} fragment is refused: {'; '.join(errors)}")
    raw_dialects = definition["expressionDialects"]
    if not isinstance(raw_dialects, list):
        raise ValueError(f"{description} expressionDialects must be a list")
    dialects: list[MetricDialect] = []
    for dialect_index, raw_dialect in enumerate(raw_dialects):
        dialect = _exact_mapping(
            raw_dialect,
            {"dialect", "expression"},
            f"{description} expressionDialects entry {dialect_index}",
        )
        dialects.append(
            MetricDialect(
                dialect=_string(
                    dialect["dialect"],
                    f"{description} expressionDialects entry {dialect_index} dialect",
                    non_empty=True,
                ),
                expression=_string(
                    dialect["expression"],
                    f"{description} expressionDialects entry {dialect_index} expression",
                    non_empty=True,
                ),
            )
        )

    raw_concepts = definition["ontologyConcepts"]
    if not isinstance(raw_concepts, list):
        raise ValueError(f"{description} ontologyConcepts must be a list")
    concepts = [
        _string(concept, f"{description} ontologyConcepts entry {concept_index}", non_empty=True)
        for concept_index, concept in enumerate(raw_concepts)
    ]

    raw_ai_context = definition["aiContext"]
    ai_context = None
    if raw_ai_context is not None:
        ai = _exact_mapping(raw_ai_context, {"synonyms", "instructions", "examples"}, f"{description} aiContext")
        ai_context = MetricAiContext(
            synonyms=_string_list(ai["synonyms"], f"{description} aiContext synonyms"),
            instructions=_string(ai["instructions"], f"{description} aiContext instructions"),
            examples=_string_list(ai["examples"], f"{description} aiContext examples"),
        )

    metric = MetricDefinition(
        name=_string(definition["name"], f"{description} name", non_empty=True),
        description=_string(definition["description"], f"{description} description"),
        expression_dialects=dialects,
        data_source_id=_string(definition["dataSourceId"], f"{description} dataSourceId", non_empty=True),
        source_table=_string(definition["sourceTable"], f"{description} sourceTable", non_empty=True),
        default_time_grain=_optional_string(definition["defaultTimeGrain"], f"{description} defaultTimeGrain"),
        unit=_optional_string(definition["unit"], f"{description} unit"),
        return_type=_optional_string(definition["returnType"], f"{description} returnType"),
        ai_context=ai_context,
        ontology_concepts=concepts,
        defined_by=_optional_string(definition["definedBy"], f"{description} definedBy"),
        effective_from=_optional_string(definition["effectiveFrom"], f"{description} effectiveFrom"),
        fragment=fragment,
        label=_optional_string(definition.get("label"), f"{description} label"),
    )
    _validate_metric_definition(metric)
    return metric


def _validate_metric_definition(definition: MetricDefinition) -> None:
    if not isinstance(definition, MetricDefinition):
        raise ValueError("definition must be a MetricDefinition")
    _string(definition.name, "definition name", non_empty=True)
    _string(definition.description, "definition description")
    _string(definition.data_source_id, "definition data_source_id", non_empty=True)
    _string(definition.source_table, "definition source_table", non_empty=True)
    _validate_definition_body(definition)
    for field_name in ("default_time_grain", "unit", "return_type", "defined_by", "effective_from"):
        _optional_string(getattr(definition, field_name), f"definition {field_name}")
    label_error = check_metric_label(definition.label, "definition label")
    if label_error:
        raise ValueError(label_error)
    if not isinstance(definition.ontology_concepts, list):
        raise ValueError("definition ontology_concepts must be a list")
    for index, concept in enumerate(definition.ontology_concepts):
        _string(concept, f"definition ontology_concepts entry {index}", non_empty=True)
    _validate_definition_ai_context(definition.ai_context)


def _validate_definition_body(definition: MetricDefinition) -> None:
    if not isinstance(definition.expression_dialects, list):
        raise ValueError("definition expression_dialects must be a list")
    shape_error = body_shape_error(bool(definition.expression_dialects), definition.fragment is not None)
    if shape_error is not None:
        raise ValueError(f"definition: {shape_error}")
    for index, dialect in enumerate(definition.expression_dialects):
        if not isinstance(dialect, MetricDialect):
            raise ValueError(f"definition expression_dialects entry {index} must be a MetricDialect")
        _string(dialect.dialect, f"definition expression_dialects entry {index} dialect", non_empty=True)
        _string(dialect.expression, f"definition expression_dialects entry {index} expression", non_empty=True)


def _validate_definition_ai_context(ai_context: MetricAiContext | None) -> None:
    if ai_context is None:
        return
    if not isinstance(ai_context, MetricAiContext):
        raise ValueError("definition ai_context must be a MetricAiContext")
    _string_list(ai_context.synonyms, "definition ai_context synonyms")
    _string(ai_context.instructions, "definition ai_context instructions")
    _string_list(ai_context.examples, "definition ai_context examples")


def _mapping_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"offset plan payload contains duplicate key {key!r}")
        value[key] = item
    return value


def _exact_mapping(value: object, keys: AbstractSet[str], description: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{description} must be an object")
    if set(value) != keys:
        raise ValueError(f"{description} must contain exactly {sorted(keys)}")
    return value


def _integer(value: object, description: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{description} must be an integer")
    return value


def _non_negative_integer(value: object, description: str) -> int:
    result = _integer(value, description)
    if result < 0:
        raise ValueError(f"{description} must be non-negative")
    return result


def _string(value: object, description: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{description} must be a string")
    if non_empty and not value.strip():
        raise ValueError(f"{description} must be non-empty")
    return value


def _optional_string(value: object, description: str) -> str | None:
    if value is None:
        return None
    return _string(value, description)


def _string_list(value: object, description: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{description} must be a list")
    return [_string(item, f"{description} entry {index}") for index, item in enumerate(value)]

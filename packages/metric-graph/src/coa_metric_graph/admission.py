# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Strict import/export and independently supplied source-policy admission."""

from __future__ import annotations

import errno
import json
import math
from collections.abc import Hashable
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal, cast

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from yaml.nodes import MappingNode
from yaml.tokens import AliasToken, AnchorToken, TagToken

from coa_metric_graph.grammar import BodyRuleError, BodySyntaxError, parse_body
from coa_metric_graph.measure_models import DefinitionRefusal, PositionedRefusal, located, pointer
from coa_metric_graph.metadata import validate_metadata
from coa_metric_graph.models import (
    AdmissionError,
    Body,
    Catalog,
    Metric,
    Parameter,
    PredicatePolicy,
    Preset,
    Source,
)
from coa_metric_graph.values import decimal_token, decimal_value, normalize, unicode_string, valid_iri

MAX_INPUT_BYTES = 131072
MAX_ROWS = 100_000
MAX_SIGNIFICANT_DIGITS = 38
MAX_GROUPS = 10_000
DEFAULT_MAX_GROUPS = 1000
POLICY_FLAGS = {
    "functional": "functional",
    "inverseFunctional": "inverse_functional",
    "iriValued": "iri_valued",
    "multiValued": "multi_valued",
}
UNUSABLE_PATH_ERRNOS = {errno.ENAMETOOLONG, errno.ELOOP}


def mapping(value: object, stage: str) -> dict[str, object]:
    """Admit an object with string keys only."""
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise AdmissionError(stage, "invalid_shape", "Expected an object with string keys")
    return cast(dict[str, object], value)


def sequence(value: object, stage: str) -> list[object]:
    """Admit an array without coercing other shapes."""
    if not isinstance(value, list):
        raise AdmissionError(stage, "invalid_shape", "Expected an array")
    return cast(list[object], value)


def text(value: object, stage: str) -> str:
    """Admit a nonempty string."""
    if not isinstance(value, str) or not value:
        raise AdmissionError(stage, "invalid_type", "Expected a nonempty string")
    return value


def keys(value: dict[str, object], required: set[str], allowed: set[str], stage: str) -> None:
    """Reject missing and unknown fields rather than discard meaning."""
    if not required <= value.keys() or value.keys() - allowed:
        raise AdmissionError(stage, "undeclared_field", "Missing or unsupported fields")


def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate JSON keys at every object depth."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise AdmissionError("import", "duplicate_key", "Duplicate JSON mapping key")
        result[key] = value
    return result


def nonfinite(value: str) -> object:
    """Reject the nonstandard JSON NaN and infinity constants."""
    raise AdmissionError("import", "invalid_type", f"Nonfinite JSON value {value} is unsupported")


def decode_json(value: str) -> object:
    """Decode numeric tokens without a binary floating-point intermediate."""
    try:
        result: object = json.loads(
            value, parse_float=decimal_token, parse_constant=nonfinite, object_pairs_hook=unique_pairs
        )
    except (ValueError, RecursionError) as error:
        if isinstance(error, AdmissionError):
            raise
        raise AdmissionError("import", "malformed_json", "Malformed JSON input") from error
    return result


def validate_request_numbers(value: object) -> None:
    """Apply strict JSON nonfinite admission to materialized library requests."""
    pending = [value]
    visited: set[int] = set()
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            nonfinite(json.dumps(item))
        elif isinstance(item, Decimal) and not item.is_finite():
            nonfinite(str(item))
        elif isinstance(item, (dict, list)) and id(item) not in visited:
            visited.add(id(item))
            pending.extend(item.values() if isinstance(item, dict) else item)


class StrictLoader(yaml.SafeLoader):
    """Reject duplicate/nonstring YAML mapping keys before construction."""

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, object]:
        """Construct a mapping without merge, key coercion or overwrite."""
        result: dict[Hashable, object] = {}
        for key_node, value_node in node.value:
            key: object = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise AdmissionError("import", "invalid_shape", "YAML mapping keys must be strings")
            if key in result:
                raise AdmissionError("import", "duplicate_key", "Duplicate YAML mapping key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def read_text(path: str | Path, stage: str) -> str:
    """Read a bounded local file without URL resolution."""
    try:
        with Path(path).open("rb") as handle:
            data = handle.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES:
            raise AdmissionError(stage, "resource_limit", "Input exceeds 128 KiB")
        return data.decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise AdmissionError(stage, "invalid_file", "Input is not a readable local UTF-8 file") from error


def read_json(path: str | Path, stage: str = "import") -> object:
    """Read a strict local JSON input."""
    return decode_json(read_text(path, stage))


def decode_yaml(raw: str) -> dict[str, object]:
    """Decode a single admitted snapshot without rereading a mutable file."""
    try:
        if any(isinstance(token, (AliasToken, AnchorToken, TagToken)) for token in yaml.scan(raw)):
            raise AdmissionError("import", "unsupported_yaml", "YAML tags, anchors and aliases are unsupported")
        result: object = yaml.load(raw, Loader=StrictLoader)
    except (yaml.YAMLError, RecursionError) as error:
        raise AdmissionError("import", "malformed_yaml", "Malformed YAML document") from error
    return mapping(result, "import")


def validate_schema(name: str, value: object) -> None:
    """Validate complete data against one packaged immutable schema."""
    schema = mapping(decode_json(files("coa_metric_graph").joinpath("schemas", name).read_text()), "definition")
    error = best_match(Draft202012Validator(schema).iter_errors(value))
    while error is not None and error.parent is not None and error.parent.validator in {"oneOf", "anyOf"}:
        error = error.parent  # the instance that matches no branch, not a sibling inside one branch
    if error is not None:  # the refusal names the offending element and the schema rule
        path = [str(part) for part in error.absolute_path]
        rule = (
            "segment.schema" if path[:1] == ["metrics"] else "envelope.schema" if "ossie" in name else "catalog.schema"
        )
        refusal = AdmissionError("definition", "schema_validation", f"Input fails {name}")
        raise DefinitionRefusal(refusal, pointer(*path), rule)


def envelope_payload(envelope: dict[str, object]) -> dict[str, object]:
    """Admit the finite preserved native envelope and exactly one COA extension."""
    keys(
        envelope,
        {"version", "name", "datasets", "custom_extensions"},
        {"version", "name", "description", "datasets", "custom_extensions"},
        "definition",
    )
    validate_schema("ossie-schema.pinned.json", envelope)
    datasets = sequence(envelope["datasets"], "definition")
    extensions = sequence(envelope["custom_extensions"], "definition")
    if len(datasets) != 1 or len(extensions) != 1:
        raise AdmissionError("definition", "unsupported_profile", "Exactly one dataset and COA extension are supported")
    dataset = mapping(datasets[0], "definition")
    keys(dataset, {"name", "source"}, {"name", "source", "description"}, "definition")
    extension = mapping(extensions[0], "definition")
    if extension["vendor_name"] != "COA":
        raise AdmissionError("definition", "unsupported_profile", "The model extension vendor must be COA")
    payload = mapping(decode_json(text(extension["data"], "definition")), "definition")
    validate_schema("coa-sparql-profile.schema.json", payload)
    return payload


def parameter(name: str, value: object, at: str = "") -> Parameter:
    """Admit a parameter and its type-specific binding metadata; a refusal names the parameter and rule."""
    with located(at + pointer("parameters", name), "parameter"):
        return bounded_parameter(name, mapping(value, "definition"), at + pointer("parameters", name))


def bounded_parameter(name: str, raw: dict[str, object], at: str) -> Parameter:
    """A parameter's ordered bounds, allowed values and in-bounds default."""
    kind = cast(Literal["number", "enum", "entity"], raw["type"])
    lower = decimal_value(raw["minimum"], stage="definition") if "minimum" in raw else None
    upper = decimal_value(raw["maximum"], stage="definition") if "maximum" in raw else None
    if lower is not None and upper is not None and lower > upper:
        with located(at, "parameter.bounds"):
            raise AdmissionError("definition", "bad_definition", "Numeric bounds must be ordered")
    allowed = tuple(
        unicode_string(item, stage="definition") for item in sequence(raw.get("allowedValues", []), "definition")
    )
    item = Parameter(name=name, type=kind, minimum=lower, maximum=upper, allowed_values=allowed)
    if "default" in raw:
        with located(at, "parameter.default"):
            default = normalize(item, raw["default"], stage="definition")
        return item.model_copy(update={"has_default": True, "default": default})
    return item


def line_column(text_value: str, offset: int) -> tuple[int, int]:
    """The 1-based line and column of a character offset."""
    line = text_value.count("\n", 0, offset) + 1
    return line, offset - (text_value.rfind("\n", 0, offset) + 1) + 1


def located_body(raw: dict[str, object], member: str, parameters: set[str], predicates: set[str], at: str) -> Body:
    """Parse a text body; a syntax refusal names /body, the rule and the offending token's line and column."""
    body_text = text(raw["body"], "definition")
    try:
        return parse_body(body_text, member, parameters, predicates)
    except BodyRuleError as error:
        raise DefinitionRefusal(error, f"{at}/body", error.rule) from error
    except BodySyntaxError as error:
        raise PositionedRefusal(
            error, f"{at}/body", "segment.body.syntax", *line_column(body_text, error.offset)
        ) from error


def metric(raw: dict[str, object], source_id: str, predicates: set[str], at: str = "") -> Metric:
    """Admit a metric body, every governed default and every preset."""
    if raw["dataSourceId"] != source_id:
        with located(f"{at}/dataSourceId", "segment.source"):
            raise AdmissionError("definition", "incompatible_source", "A metric refers to a different source")
    parameter_map = mapping(raw["parameters"], "definition")
    parameters = tuple(parameter(name, value, at) for name, value in parameter_map.items())
    presets: list[Preset] = []
    for name, values in mapping(raw.get("presets", {}), "definition").items():
        with located(at + pointer("presets", name), "segment.preset"):
            presets.append(preset_entry(name, mapping(values, "definition"), parameters))
    member = text(raw["memberKey"], "definition")[1:]
    body = located_body(raw, member, set(parameter_map), predicates, at)
    return Metric(
        name=text(raw["name"], "definition"),
        source_id=source_id,
        member=member,
        body=body,
        parameters=parameters,
        presets=tuple(presets),
        entity=text(raw["entity"], "definition") if "entity" in raw else None,
    )


def preset_entry(name: str, preset: dict[str, object], parameters: tuple[Parameter, ...]) -> Preset:
    """A preset binds only declared parameters, each to a value its parameter admits."""
    if not name or preset.keys() - {item.name for item in parameters}:
        raise AdmissionError("definition", "bad_definition", "A preset binds an unknown parameter")
    normalized = tuple(
        (item.name, normalize(item, preset[item.name], stage="definition"))
        for item in parameters
        if item.name in preset
    )
    return Preset(name=name, values=normalized)


def located_metric(item: object, source_id: str, predicates: set[str], index: int) -> Metric:
    """Admit one segment; any refusal names its place in the payload and the rule."""
    at = pointer("metrics", str(index))
    with located(at, "segment"):
        return metric(mapping(item, "definition"), source_id, predicates, at)


def unique_names(metrics: tuple[Metric, ...]) -> None:
    """Segment names are unique; a repeat is located at its own position."""
    seen: set[str] = set()
    for index, item in enumerate(metrics):
        if item.name in seen:
            with located(pointer("metrics", str(index)), "catalog.unique-names"):
                raise AdmissionError("definition", "duplicate_metric", "Metric names must be unique")
        seen.add(item.name)


def load_catalog(path: str | Path) -> Catalog:
    """Validate the whole envelope and derive an admitted immutable catalog."""
    return catalog_from_yaml(read_text(path, "import"))


def catalog_from_yaml(raw: str) -> Catalog:
    """Validate a complete snapshot and retain its immutable source text."""
    envelope = decode_yaml(raw)
    payload = envelope_payload(envelope)
    source = mapping(payload["source"], "definition")
    source_id = text(source["id"], "definition")
    graph = valid_iri(source["graph"])
    predicates = tuple(valid_iri(item) for item in sequence(source["allowedPredicates"], "definition"))
    metrics = tuple(
        located_metric(item, source_id, set(predicates), index)
        for index, item in enumerate(sequence(payload["metrics"], "definition"))
    )
    unique_names(metrics)
    dataset = mapping(sequence(envelope["datasets"], "definition")[0], "definition")
    validate_metadata(text(dataset["source"], "definition"), metrics, graph)
    return Catalog(
        envelope=envelope,
        payload=payload,
        source_id=source_id,
        graph=graph,
        predicates=predicates,
        metrics=metrics,
        admitted_yaml=raw,
    )


def local_trig(path: Path, directory: Path) -> Path:
    """Resolve an existing local .trig file; a too-long name or symlink loop is invalid_file."""
    try:
        path = (directory / path).resolve() if not path.is_absolute() else path.resolve()
        usable = path.is_file() and path.suffix.lower() == ".trig"
    except RuntimeError as error:  # Path.resolve reports a symlink loop this way before Python 3.13
        if isinstance(error, RecursionError):
            raise
        raise AdmissionError("configuration", "invalid_file", "A source path loops through symlinks") from error
    except OSError as error:
        if error.errno not in UNUSABLE_PATH_ERRNOS:
            raise
        raise AdmissionError("configuration", "invalid_file", "A source path is too long or loops") from error
    if not usable:
        raise AdmissionError("configuration", "invalid_file", "A source must be an existing local TriG file")
    return path


def predicate_declaration(predicate: str, value: object, trusted: tuple[str, ...]) -> PredicatePolicy:
    """Admit one trusted predicate's cardinality, IRI-valuedness and datatype declarations."""
    if predicate not in trusted:
        raise AdmissionError("configuration", "predicate_scope", "A declared predicate is not trusted")
    raw = mapping(value, "configuration")
    keys(raw, set(), set(POLICY_FLAGS) | {"datatypes"}, "configuration")
    flags = {name: raw.get(key, False) for key, name in POLICY_FLAGS.items()}
    if any(not isinstance(flag, bool) for flag in flags.values()):
        raise AdmissionError("configuration", "invalid_type", "Predicate declarations must be booleans")
    if flags["functional"] and flags["multi_valued"]:
        raise AdmissionError("configuration", "invalid_shape", "A predicate cannot be functional and multi-valued")
    datatypes = tuple(
        valid_iri(item, stage="configuration") for item in sequence(raw.get("datatypes", []), "configuration")
    )
    return PredicatePolicy(predicate=predicate, datatypes=datatypes, **cast(dict[str, bool], flags))


def group_limit(value: object) -> int:
    """Admit the maximum number of groups a grouped read may return (overflow refuses first)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_GROUPS:
        raise AdmissionError("configuration", "invalid_type", f"max_groups must be an integer from 1 to {MAX_GROUPS}")
    return value


def digit_limit(value: object) -> int | None:
    """A declared numeric precision: an integer from 1 to 38 significant digits, or undeclared."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SIGNIFICANT_DIGITS:
        raise AdmissionError("configuration", "invalid_type", "significant_digits must be an integer from 1 to 38")
    return value


def datetime_storage(value: object) -> Literal["lexical", "utc"]:
    """How the engine stores xsd:dateTime: its lexical form (RDFLib) or a UTC instant (Neptune)."""
    if value not in ("lexical", "utc"):
        raise AdmissionError("configuration", "invalid_type", 'datetime_storage must be "lexical" or "utc"')
    return value


def fact_identity(value: object, predicates: tuple[str, ...]) -> tuple[str, ...] | None:
    """The trusted fact predicates whose objects each are one real fact with one IRI, or unrecorded."""
    if value is None:
        return None
    record = tuple(valid_iri(item, stage="configuration") for item in sequence(value, "configuration"))
    if not set(record) <= set(predicates):
        raise AdmissionError("configuration", "predicate_scope", "A fact identity predicate is not trusted")
    return record


def source_entry(name: str, value: object, directory: Path) -> Source:
    """Admit positive local execution settings without imported authority."""
    raw = mapping(value, "configuration")
    required = {"dataset_path", "graph", "allowed_predicates", "max_rows", "timeout_seconds"}
    optional = {"predicate_policy", "max_groups", "significant_digits", "datetime_storage", "fact_identity"}
    keys(raw, required, required | optional, "configuration")
    path_text = text(raw["dataset_path"], "configuration")
    if "://" in path_text or path_text.startswith("file:") or "\x00" in path_text:
        raise AdmissionError("configuration", "invalid_file", "A source must be a local filesystem path")
    path = local_trig(Path(path_text), directory)
    rows = raw["max_rows"]
    if isinstance(rows, bool) or not isinstance(rows, int) or not 1 <= rows <= MAX_ROWS:
        raise AdmissionError("configuration", "invalid_type", f"max_rows must be an integer from 1 to {MAX_ROWS}")
    timeout = decimal_value(raw["timeout_seconds"], stage="configuration")
    seconds = float(timeout)
    if timeout <= 0 or seconds <= 0 or not math.isfinite(seconds):
        raise AdmissionError("configuration", "invalid_type", "timeout_seconds must be positive and finite")
    predicates = tuple(
        valid_iri(item, stage="configuration") for item in sequence(raw["allowed_predicates"], "configuration")
    )
    if not predicates or len(set(predicates)) != len(predicates):
        raise AdmissionError("configuration", "invalid_shape", "Trusted predicates must be nonempty and unique")
    declarations = mapping(raw.get("predicate_policy", {}), "configuration")
    return Source(
        id=name,
        dataset_path=str(path),
        graph=valid_iri(raw["graph"], stage="configuration"),
        predicates=predicates,
        max_rows=rows,
        timeout_seconds=seconds,
        predicate_policy=tuple(predicate_declaration(iri, item, predicates) for iri, item in declarations.items()),
        fact_identity=fact_identity(raw.get("fact_identity"), predicates),
        max_groups=group_limit(raw.get("max_groups", DEFAULT_MAX_GROUPS)),
        significant_digits=digit_limit(raw.get("significant_digits")),
        datetime_storage=datetime_storage(raw.get("datetime_storage", "lexical")),
    )


def load_sources(path: str | Path) -> dict[str, Source]:
    """Validate all trusted configuration entries before any execution."""
    raw = mapping(read_json(path, "configuration"), "configuration")
    keys(raw, {"sources"}, {"sources"}, "configuration")
    entries = mapping(raw["sources"], "configuration")
    if not entries:
        raise AdmissionError("configuration", "invalid_shape", "No trusted sources are configured")
    return {
        text(name, "configuration"): source_entry(name, value, Path(path).resolve().parent)
        for name, value in entries.items()
    }


def canonical_json(value: object) -> str:
    """Serialize exact numeric scalars without Decimal-to-float conversion."""
    if isinstance(value, Decimal):
        decimal_value(value, stage="export")
        return str(value)
    if isinstance(value, dict):
        items = mapping(value, "export")
        return (
            "{"
            + ",".join(json.dumps(key, ensure_ascii=False) + ":" + canonical_json(item) for key, item in items.items())
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if value is None or isinstance(value, (str, int, bool)):
        return json.dumps(value, ensure_ascii=False)
    raise AdmissionError("export", "invalid_type", "Unsupported export scalar")


def export_catalog(catalog: Catalog) -> str:
    """Normalize admitted meaning or preserve a revalidated bounded snapshot."""
    if not catalog.admitted_yaml or len(catalog.admitted_yaml.encode("utf-8")) > MAX_INPUT_BYTES:
        raise AdmissionError("export", "resource_limit", "No bounded admitted snapshot is available")
    snapshot = catalog_from_yaml(catalog.admitted_yaml)
    if snapshot != catalog:
        raise AdmissionError("export", "stale_catalog", "The admitted snapshot no longer matches the catalog")
    envelope = dict(snapshot.envelope)
    envelope["custom_extensions"] = [{"vendor_name": "COA", "data": canonical_json(snapshot.payload)}]
    validate_schema("ossie-schema.pinned.json", envelope)
    validate_schema("coa-sparql-profile.schema.json", snapshot.payload)
    normalized = yaml.safe_dump(envelope, sort_keys=False, allow_unicode=True)
    if len(normalized.encode("utf-8")) <= MAX_INPUT_BYTES:
        return normalized
    return snapshot.admitted_yaml

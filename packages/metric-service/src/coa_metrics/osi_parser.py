# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""OSI v1.0 YAML parser and serializer for metric import/export.

Parses OSI YAML documents into internal metric representations and
serializes internal metrics back to OSI YAML format.

OSI spec version: v1.0 (pinned in manifest as osi_spec_version: "1.0").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
import yaml
from coa_common.governed_model._shape import preview

from coa_metrics.constants import VALID_SQL_DIALECTS, SqlDialect


class _SourceFloat(float):
    """A YAML float that keeps its source text until the document is normalized."""

    text: str

    def __new__(cls, value: float, text: str) -> _SourceFloat:
        """The float ``value`` decoded from ``text``."""
        obj = super().__new__(cls, value)
        obj.text = text
        return obj


class _ExactLoader(yaml.SafeLoader):
    """SafeLoader whose floats keep their source text, so fragment numbers can stay exact.

    Repeated keys and explicit tags are read as SafeLoader does but named in ``findings``: other imports refuse both.
    """

    def __init__(self, stream: str) -> None:
        """A loader over ``stream`` with no findings yet."""
        super().__init__(stream)
        self.findings: list[str] = []
        self._merged_pairs = 0
        self._flattened: set[int] = set()
        self._flattening: set[int] = set()

    def compose_node(self, parent: Any, index: Any) -> Any:
        """The node, after naming an explicit tag on it."""
        event = self.peek_event()  # type: ignore[no-untyped-call]
        implicit = getattr(event, "implicit", True)
        explicit = not any(implicit) if isinstance(implicit, tuple) else not implicit
        tag = getattr(event, "tag", None)
        if tag not in (None, "!") and explicit:
            self.findings.append(f"line {event.start_mark.line + 1}: the explicit YAML tag {tag!r} was read as written")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        """The mapping, after naming each key YAML builds as one already seen (``true``/``True``, ``1``/``1.0``).

        A merge key (``<<``) merges and is no repeat.
        """
        seen: set[Any] = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag == "tag:yaml.org,2002:merge":
                continue
            if key.tag == "tag:yaml.org,2002:value":
                key.tag = "tag:yaml.org,2002:str"
            built = self.construct_object(key, deep=True)
            try:
                repeated = built in seen
                seen.add(built)
            except TypeError:  # an unhashable key is refused by the constructor below
                continue
            if repeated:
                self.findings.append(
                    f"line {key.start_mark.line + 1}: the key {key.value!r} appears twice in one mapping; "
                    "the later value was imported"
                )
        return dict(super().construct_mapping(node, deep=deep))

    def flatten_mapping(self, node: Any) -> None:
        """Merge each ``<<`` into ``node`` as SafeLoader does, refusing past the alias cap before the pairs are copied.

        Chained ``<<: [*a, *a]`` doubles the pairs per level, so copies count against ``_MAX_ALIAS_VALUES`` as made.
        """
        if id(node) in self._flattened:
            return
        if id(node) in self._flattening:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark, "a merge key names a mapping that contains it"
            )
        self._flattening.add(id(node))
        merged: list[Any] = []
        own: list[Any] = []
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                merged.extend(self._merge_pairs(node, value_node))
                continue
            if key_node.tag == "tag:yaml.org,2002:value":
                key_node.tag = "tag:yaml.org,2002:str"
            own.append((key_node, value_node))
        if merged:
            node.value = merged + own
        self._flattening.discard(id(node))
        self._flattened.add(id(node))

    def _merge_pairs(self, node: Any, value_node: Any) -> list[Any]:
        """The pairs one ``<<`` value merges into ``node``, earlier mappings of a list taking precedence."""
        if isinstance(value_node, yaml.MappingNode):
            sources = [value_node]
        elif isinstance(value_node, yaml.SequenceNode):
            sources = list(reversed(value_node.value))
        else:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"expected a mapping or list of mappings for merging, but found {value_node.id}",
                value_node.start_mark,
            )
        pairs: list[Any] = []
        for source in sources:
            if not isinstance(source, yaml.MappingNode):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"expected a mapping for merging, but found {source.id}",
                    source.start_mark,
                )
            self.flatten_mapping(source)
            self._merged_pairs += len(source.value)
            if self._merged_pairs > _MAX_ALIAS_VALUES:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"the file's merge keys (<<) would copy in more than {_MAX_ALIAS_VALUES} values",
                    value_node.start_mark,
                )
            pairs.extend(source.value)
        return pairs


def _construct_source_float(loader: _ExactLoader, node: yaml.ScalarNode) -> float:
    return _SourceFloat(loader.construct_yaml_float(node), loader.construct_scalar(node))


_ExactLoader.add_constructor("tag:yaml.org,2002:float", _construct_source_float)


def _exact_float(value: _SourceFloat) -> Decimal | float:
    """A fragment float as the exact Decimal its text denotes; non-finite values stay floats."""
    try:
        num = Decimal(value.text.replace("_", ""))
    except InvalidOperation:
        return float(value)
    return num if num.is_finite() else float(value)


MAX_FILE_CHARACTERS = 50_000_000
"""The largest OSI file read, inline or uploaded."""
MAX_FILE_BYTES = 4 * MAX_FILE_CHARACTERS
"""The largest upload read: any file within the character cap fits (UTF-8 takes at most four bytes a character)."""
_MAX_ALIAS_VALUES = 250_000
_MAX_ALIAS_CHARACTERS = MAX_FILE_CHARACTERS
"""Additional expansion beyond the literal input, including shared blocks in bulk metric imports."""
_SHARED_TEXT = 100
"""A string this long is one object however often an alias names it; shorter ones may be shared by the runtime."""


@dataclass
class _Expansion:
    """What a file writes out when every alias is written in full, and what it holds itself."""

    sizes: dict[int, tuple[int, int]] = field(default_factory=dict)
    own_values: int = 0
    own_characters: int = 0
    open_ids: set[int] = field(default_factory=set)
    texts: set[int] = field(default_factory=set)

    def size(self, node: Any) -> tuple[int, int]:
        """(values, characters) of ``node`` written out; each object is sized once."""
        if not isinstance(node, dict | list):
            return 1, self._text(node)
        if id(node) in self.open_ids:
            raise yaml.YAMLError("an alias names an object that contains it")
        if id(node) not in self.sizes:
            self.open_ids.add(id(node))
            children = [*node.keys(), *node.values()] if isinstance(node, dict) else node
            self.own_values += 1 + len(children)
            self.own_characters += 2 + 2 * len(children)
            sized = [self.size(child) for child in children]
            self.sizes[id(node)] = (1 + sum(v for v, _ in sized), 2 + sum(c + 2 for _, c in sized))
            self.open_ids.discard(id(node))
        return self.sizes[id(node)]

    def _text(self, scalar: Any) -> int:
        length = len(scalar) if isinstance(scalar, str) else len(str(scalar))
        if not isinstance(scalar, str) or length < _SHARED_TEXT or id(scalar) not in self.texts:
            self.own_characters += length
            if isinstance(scalar, str) and length >= _SHARED_TEXT:
                self.texts.add(id(scalar))
        return length


def _refuse_alias_blowup(root: Any) -> None:
    """Refuse, as invalid YAML, a file whose aliases expand past the alias caps, or that names its own container."""
    expansion = _Expansion()
    values, characters = expansion.size(root)
    if values - expansion.own_values > _MAX_ALIAS_VALUES:
        raise yaml.YAMLError(f"the file's aliases would write out more than {_MAX_ALIAS_VALUES} values")
    if characters - expansion.own_characters > _MAX_ALIAS_CHARACTERS:
        raise yaml.YAMLError(f"the file's aliases would write out more than {_MAX_ALIAS_CHARACTERS} characters")


def _normalize_floats(node: Any, exact: bool = False, seen: dict[tuple[int, bool], Any] | None = None) -> Any:
    """Plain floats everywhere, except exact Decimals inside a COA ``fragment`` body.

    Each object is rebuilt once, so an alias stays its anchor's object and is never copied out per use.
    """
    if isinstance(node, _SourceFloat):
        return _exact_float(node) if exact else float(node)
    if not isinstance(node, dict | list):
        return node
    seen = {} if seen is None else seen
    if (id(node), exact) in seen:
        return seen[(id(node), exact)]
    if isinstance(node, list):
        out_list: list[Any] = []
        seen[(id(node), exact)] = out_list
        out_list.extend(_normalize_floats(v, exact, seen) for v in node)
        return out_list
    out: dict[Any, Any] = {}
    seen[(id(node), exact)] = out
    for k, v in node.items():
        out[k] = _normalize_floats(v, exact or (k == "fragment" and isinstance(v, dict)), seen)
    return out


logger = structlog.get_logger(__name__)


class _ExportDumper(yaml.SafeDumper):
    """SafeDumper that writes text so it reads back as written: U+0085 is a YAML line break, so it is escaped."""


def _represent_text(dumper: yaml.SafeDumper, text: str) -> yaml.ScalarNode:
    # Written raw, U+0085 reads back as a space; in double quotes the emitter escapes it ("\N").
    return dumper.represent_scalar("tag:yaml.org,2002:str", text, style='"' if "\x85" in text else None)


_ExportDumper.add_representer(str, _represent_text)


def dump_yaml_text(data: Any, *, sort_keys: bool) -> str:
    """``data`` (plain JSON-like values) as block YAML, Unicode kept, that reads back as written."""
    return yaml.dump(data, Dumper=_ExportDumper, default_flow_style=False, sort_keys=sort_keys, allow_unicode=True)


# ── OSI Spec Constants ──────────────────────────────────────────────────

OSI_SPEC_VERSION = "1.0"
OSI_VENDOR_NAME = "COA"
# Keep OSI imports aligned with the Smithy SqlExpression contract. Unlike the
# generated create/update request models, OSI values are parsed into local
# dataclasses and therefore need the same bound enforced explicitly before SQL
# parsing or safety analysis.
MAX_SQL_EXPRESSION_LENGTH = 10_000

_INTERNAL_TO_OSI: dict[str, str] = {
    SqlDialect.POSTGRESQL: "ANSI_SQL",
    SqlDialect.TRINO: "ANSI_SQL",
    SqlDialect.REDSHIFT: "ANSI_SQL",
    SqlDialect.SNOWFLAKE: "SNOWFLAKE",
    SqlDialect.DATABRICKS: "DATABRICKS",
    SqlDialect.MYSQL: "ANSI_SQL",
}

_OSI_TO_INTERNAL: dict[str, str] = {
    "ANSI_SQL": SqlDialect.POSTGRESQL,
    "SNOWFLAKE": SqlDialect.SNOWFLAKE,
    "DATABRICKS": SqlDialect.DATABRICKS,
}


def osi_dialect_to_internal(osi_dialect: str) -> str:
    """Map an OSI dialect identifier to the internal dialect name.

    Raises:
        ValueError: If the OSI dialect is not recognized.
    """
    normalized = osi_dialect.strip().upper()
    # An internal dialect named directly (REDSHIFT, TRINO, ...) is legitimate OSI
    # input; pass it through case-normalized before the wire-alias map.
    if normalized in VALID_SQL_DIALECTS:
        return normalized
    internal = _OSI_TO_INTERNAL.get(normalized)
    if internal is None:
        raise ValueError(
            f"Unknown OSI dialect '{osi_dialect}'. Supported: {', '.join(sorted(_OSI_TO_INTERNAL.keys()))}"
        )
    return internal


def internal_dialect_to_osi(internal_dialect: str) -> str:
    """Map an internal dialect name to the OSI dialect identifier.

    Raises:
        ValueError: If the internal dialect has no OSI mapping.
    """
    normalized = internal_dialect.strip().upper()
    osi = _INTERNAL_TO_OSI.get(normalized)
    if osi is None:
        raise ValueError(
            f"No OSI mapping for internal dialect '{internal_dialect}'. "
            f"Supported: {', '.join(sorted(_INTERNAL_TO_OSI.keys()))}"
        )
    return osi


@dataclass
class OsiDialectExpression:
    """A single dialect + SQL expression in OSI format."""

    dialect: str  # OSI dialect (e.g., "ANSI_SQL", "SNOWFLAKE")
    expression: str


@dataclass
class OsiCustomExtension:
    """COA vendor extension data in OSI format."""

    data_source_id: str = ""
    source_table: str = ""
    unit: str = ""
    return_type: str = ""
    time_dimension: str = ""
    ontology_concepts: list[str] = field(default_factory=list)
    defined_by: str = ""
    effective_from: str = ""
    # A fragment metric's body, in COA storage form (snake_case, lower-case enums). OSI has
    # no native field for it, so it round-trips inside the COA vendor extension; other
    # tools ignore it (export is lossy for them, lossless COA-to-COA).
    fragment: dict[str, Any] | None = None
    # Display-only metric label. ``None`` means no label. Read string-only: a
    # YAML ``label: yes`` or ``label: [a]`` is never converted to a string;
    # ``label_error`` records it so import fails that metric alone.
    label: str | None = None
    label_error: str | None = None


@dataclass
class OsiAiContext:
    """AI context in OSI YAML format — structured object with synonyms, instructions, examples."""

    synonyms: list[str] = field(default_factory=list)
    instructions: str = ""
    examples: list[str] = field(default_factory=list)


@dataclass
class OsiMetric:
    """A single metric in OSI YAML format."""

    name: str
    description: str
    expression: list[OsiDialectExpression]
    ai_context: OsiAiContext | None = None
    custom_extensions: OsiCustomExtension | None = None


@dataclass
class OsiDataset:
    """A dataset reference in OSI YAML format."""

    name: str
    source: str = ""
    data_source_id: str = ""
    description: str = ""
    synonyms: list[str] = field(default_factory=list)


@dataclass
class OsiDocument:
    """Top-level OSI YAML document."""

    osi_spec_version: str = OSI_SPEC_VERSION
    datasets: list[OsiDataset] = field(default_factory=list)
    metrics: list[OsiMetric] = field(default_factory=list)


def _opt_str(mapping: dict[str, Any], key: str) -> str:
    """Read an optional scalar as a string, treating an explicit YAML ``null`` as absent.

    ``str(mapping.get(key, ""))`` turns ``key: null`` into the truthy string ``"None"``,
    which then sails past every downstream emptiness check.
    """
    value = mapping.get(key)
    return "" if value is None else str(value)


def _opt_str_list(mapping: dict[str, Any], key: str) -> list[str]:
    """Read an optional list of scalars, treating ``null`` or a non-list as empty.

    ``mapping.get(key, [])`` returns ``None`` for an explicit ``key: null`` and
    iterating that raises ``TypeError``. A bare scalar is wrapped rather than
    iterated character-by-character.
    """
    value = mapping.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        value = [value]
    return [str(item) for item in value if item]


@dataclass
class ParseError:
    """A single parse error with location context."""

    path: str
    message: str


@dataclass
class ParseWarning:
    """A non-fatal parse finding — the document is usable but something was ignored."""

    path: str
    message: str


@dataclass
class ParseResult:
    """Result of parsing an OSI YAML document."""

    document: OsiDocument | None
    errors: list[ParseError]
    warnings: list[ParseWarning] = field(default_factory=list)

    @property
    def success(self) -> bool:
        """Whether parsing produced a document with no errors (warnings do not block)."""
        return self.document is not None and len(self.errors) == 0


_PROBLEM_LIMIT = 100
_ERROR_LIMIT = 50
"""The most errors one parse reports, then a count of the rest: a file of many bad entries gets a short answer."""
_QUOTED = re.compile(r"""\s*(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""")


def yaml_error_message(exc: Exception) -> str:
    """Where and why a file does not read as YAML, in a bounded message that never repeats the file's text.

    The YAML library quotes what it read (an alias or tag name, a character): the quote is dropped.
    """
    problem = getattr(exc, "problem", None)
    mark = getattr(exc, "problem_mark", None)
    if isinstance(exc, yaml.MarkedYAMLError) and mark is not None:
        reason = f": {_QUOTED.sub('', problem)[:_PROBLEM_LIMIT]}" if isinstance(problem, str) else ""
        return f"Invalid YAML at line {mark.line + 1}, column {mark.column + 1}{reason}"
    if isinstance(exc, yaml.reader.ReaderError):
        return f"Invalid YAML at character {exc.position + 1}: a control character YAML does not allow"
    if isinstance(exc, yaml.YAMLError) and not isinstance(exc, yaml.MarkedYAMLError):
        return f"Invalid YAML: {str(exc)[:_PROBLEM_LIMIT]}"  # this module's own alias refusals
    return "Invalid YAML"


def load_yaml(content: str) -> tuple[Any, list[str]]:
    """The file as the parser reads it, and what the reading names (a repeated key, an explicit tag).

    Raises ``yaml.YAMLError`` for a file whose aliases would write out too much or name their own container.
    """
    loader = _ExactLoader(content)
    try:
        loaded = loader.get_single_data()
    finally:
        loader.dispose()
    _refuse_alias_blowup(loaded)
    return _normalize_floats(loaded), loader.findings


def parse_osi_yaml(content: str) -> ParseResult:
    """Parse an OSI YAML string into an OsiDocument (ParseResult carries the document or errors)."""
    errors: list[ParseError] = []
    warnings: list[ParseWarning] = []
    if len(content) > MAX_FILE_CHARACTERS:
        message = f"the file is larger than {MAX_FILE_CHARACTERS} characters"
        return ParseResult(document=None, errors=[ParseError(path="$", message=message)])

    try:
        raw, findings = load_yaml(content)
        warnings += [ParseWarning(path="$", message=finding) for finding in findings]
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:  # too deep, too many digits, a list key
        return ParseResult(
            document=None,
            errors=[ParseError(path="$", message=yaml_error_message(exc))],
        )

    if not isinstance(raw, dict):
        return ParseResult(
            document=None,
            errors=[ParseError(path="$", message="OSI document must be a YAML mapping")],
        )

    spec_version = raw.get("osi_spec_version", "")
    if not spec_version:
        errors.append(ParseError(path="$.osi_spec_version", message="Missing required field 'osi_spec_version'"))
    elif str(spec_version) != OSI_SPEC_VERSION:
        errors.append(
            ParseError(
                path="$.osi_spec_version",
                message=f"Unsupported OSI spec version {preview(spec_version)}. Expected '{OSI_SPEC_VERSION}'",
            )
        )

    datasets = _parse_datasets(raw.get("datasets", []), errors)

    metrics = _parse_metrics(raw.get("metrics", []), errors, warnings)

    if len(errors) > _ERROR_LIMIT:
        errors = [*errors[:_ERROR_LIMIT], ParseError(path="$", message=f"and {len(errors) - _ERROR_LIMIT} more errors")]
    if errors:
        return ParseResult(document=None, errors=errors, warnings=warnings)

    return ParseResult(
        document=OsiDocument(
            osi_spec_version=str(spec_version),
            datasets=datasets,
            metrics=metrics,
        ),
        errors=[],
        warnings=warnings,
    )


def _parse_datasets(raw_datasets: Any, errors: list[ParseError]) -> list[OsiDataset]:
    """Parse the datasets section of an OSI document."""
    if not raw_datasets:
        return []

    if not isinstance(raw_datasets, list):
        errors.append(ParseError(path="$.datasets", message="'datasets' must be a list"))
        return []

    datasets: list[OsiDataset] = []
    for i, ds in enumerate(raw_datasets):
        path = f"$.datasets[{i}]"
        if not isinstance(ds, dict):
            errors.append(ParseError(path=path, message="Dataset entry must be a mapping"))
            continue

        name = ds.get("name", "")
        if not name:
            errors.append(ParseError(path=f"{path}.name", message="Dataset 'name' is required"))
            continue

        datasets.append(
            OsiDataset(
                name=str(name),
                source=_opt_str(ds, "source"),
                data_source_id=_opt_str(ds, "data_source_id"),
                description=_opt_str(ds, "description"),
                synonyms=_opt_str_list(ds, "synonyms"),
            )
        )

    return datasets


def _parse_metrics(raw_metrics: Any, errors: list[ParseError], warnings: list[ParseWarning]) -> list[OsiMetric]:
    """Parse the metrics section of an OSI document."""
    if not raw_metrics:
        errors.append(ParseError(path="$.metrics", message="At least one metric is required"))
        return []

    if not isinstance(raw_metrics, list):
        errors.append(ParseError(path="$.metrics", message="'metrics' must be a list"))
        return []

    metrics: list[OsiMetric] = []
    for i, m in enumerate(raw_metrics):
        path = f"$.metrics[{i}]"
        if not isinstance(m, dict):
            errors.append(ParseError(path=path, message="Metric entry must be a mapping"))
            continue

        metric = _parse_single_metric(m, path, errors, warnings)
        if metric:
            metrics.append(metric)

    return metrics


def _warn_vendor_prefixed_keys(raw: dict[str, Any], path: str, warnings: list[ParseWarning]) -> None:
    """Flag `x_*` keys on a metric — they are not OSI v1.0 and would otherwise be dropped silently.

    COA metadata belongs under the spec-defined `custom_extensions` list.
    """
    for key in raw:
        if not (isinstance(key, str) and key.lower().startswith("x_")):
            continue
        message = (
            f"Vendor-prefixed key '{key}' is not part of OSI v1.0 and was ignored. "
            f"Put {OSI_VENDOR_NAME} metadata under custom_extensions: "
            f"[{{vendor_name: {OSI_VENDOR_NAME}, data: {{...}}}}]"
        )
        warnings.append(ParseWarning(path=f"{path}.{key}", message=message))
        logger.warning("osi_vendor_key_ignored", path=path, key=key, metric=str(raw.get("name", "")))


def _warn_top_level_label(raw: dict[str, Any], path: str, warnings: list[ParseWarning]) -> None:
    """Flag a top-level ``label:`` on a metric — COA reads the label only from its custom extension."""
    if "label" not in raw:
        return
    message = (
        "Top-level 'label' is not part of OSI v1.0 metrics and was ignored. "
        f"Put the label under custom_extensions: [{{vendor_name: {OSI_VENDOR_NAME}, data: {{label: ...}}}}]"
    )
    warnings.append(ParseWarning(path=f"{path}.label", message=message))
    logger.warning("osi_top_level_label_ignored", path=path, metric=str(raw.get("name", "")))


def _parse_single_metric(
    raw: dict[str, Any], path: str, errors: list[ParseError], warnings: list[ParseWarning]
) -> OsiMetric | None:
    """Parse a single metric entry."""
    _warn_vendor_prefixed_keys(raw, path, warnings)
    _warn_top_level_label(raw, path, warnings)

    name = raw.get("name", "")
    if not name:
        errors.append(ParseError(path=f"{path}.name", message="Metric 'name' is required"))
        return None

    description = raw.get("description", "")
    if not description:
        errors.append(ParseError(path=f"{path}.description", message="Metric 'description' is required"))
        return None

    expression_raw = raw.get("expression", {})
    dialects_raw = expression_raw.get("dialects", []) if isinstance(expression_raw, dict) else []
    # Parse custom extensions (COA vendor) up front: a fragment metric needs no dialects.
    custom_ext = _parse_custom_extensions(raw.get("custom_extensions", []), path)
    has_fragment = bool(custom_ext and custom_ext.fragment)

    if not dialects_raw and not has_fragment:
        errors.append(
            ParseError(path=f"{path}.expression.dialects", message="At least one dialect expression is required")
        )
        return None
    if not isinstance(dialects_raw, list):
        errors.append(ParseError(path=f"{path}.expression.dialects", message="'dialects' must be a list"))
        return None

    dialect_expressions = [
        parsed
        for j, d in enumerate(dialects_raw)
        if (parsed := _parse_dialect(d, f"{path}.expression.dialects[{j}]", errors)) is not None
    ]
    if not dialect_expressions and not has_fragment:
        return None  # every listed dialect was invalid (errors recorded above)

    return OsiMetric(
        name=str(name),
        description=str(description),
        expression=dialect_expressions,
        ai_context=_parse_ai_context(raw.get("ai_context")),
        custom_extensions=custom_ext,
    )


def _parse_dialect(d: Any, d_path: str, errors: list[ParseError]) -> OsiDialectExpression | None:
    """One ``expression.dialects`` entry, or None with its error recorded."""
    if not isinstance(d, dict):
        errors.append(ParseError(path=d_path, message="Dialect entry must be a mapping"))
        return None
    dialect = d.get("dialect", "")
    expr = d.get("expression", "")
    if not dialect:
        errors.append(ParseError(path=f"{d_path}.dialect", message="'dialect' is required"))
        return None
    if not expr:
        errors.append(ParseError(path=f"{d_path}.expression", message="'expression' is required"))
        return None
    expression = str(expr)
    if len(expression) > MAX_SQL_EXPRESSION_LENGTH:
        message = f"'expression' must be at most {MAX_SQL_EXPRESSION_LENGTH} characters"
        errors.append(ParseError(path=f"{d_path}.expression", message=message))
        return None
    return OsiDialectExpression(dialect=str(dialect), expression=expression)


def _parse_ai_context(raw: Any) -> OsiAiContext | None:
    """Parse ai_context from OSI YAML — structured object with synonyms, instructions, examples."""
    if not raw:
        return None
    if isinstance(raw, str):
        # Legacy: plain string → store as instructions
        return OsiAiContext(instructions=raw)
    if isinstance(raw, dict):
        return OsiAiContext(
            synonyms=_opt_str_list(raw, "synonyms"),
            instructions=_opt_str(raw, "instructions"),
            examples=_opt_str_list(raw, "examples"),
        )
    return None


def _parse_custom_extensions(raw_extensions: Any, path: str) -> OsiCustomExtension | None:
    """Parse COA custom extensions from a metric."""
    if not isinstance(raw_extensions, list):
        return None

    for ext in raw_extensions:
        if not isinstance(ext, dict):
            continue
        vendor = ext.get("vendor_name")
        if isinstance(vendor, str) and vendor.upper() == OSI_VENDOR_NAME:
            data = ext.get("data", {})
            if not isinstance(data, dict):
                continue
            raw_label = data.get("label")
            label: str | None = None
            label_error: str | None = None
            if isinstance(raw_label, str):
                label = raw_label
            elif raw_label is not None:
                label_error = "label must be a string"
            return OsiCustomExtension(
                data_source_id=_opt_str(data, "data_source_id"),
                source_table=_opt_str(data, "source_table"),
                unit=_opt_str(data, "unit"),
                return_type=_opt_str(data, "return_type"),
                time_dimension=_opt_str(data, "time_dimension"),
                ontology_concepts=_opt_str_list(data, "ontology_concepts"),
                defined_by=_opt_str(data, "defined_by"),
                effective_from=_opt_str(data, "effective_from"),
                fragment=data["fragment"] if isinstance(data.get("fragment"), dict) else None,
                label=label,
                label_error=label_error,
            )

    return None


def serialize_osi_yaml(document: OsiDocument) -> str:
    """Serialize an OsiDocument to an OSI v1.0 YAML string."""
    output: dict[str, Any] = {
        "osi_spec_version": document.osi_spec_version,
    }

    if document.datasets:
        output["datasets"] = [_serialize_dataset(ds) for ds in document.datasets]

    output["metrics"] = [_serialize_metric(m) for m in document.metrics]

    return dump_yaml_text(output, sort_keys=False)


def _serialize_dataset(dataset: OsiDataset) -> dict[str, Any]:
    """Serialize a single dataset to dict for YAML output."""
    result: dict[str, Any] = {"name": dataset.name}
    if dataset.source:
        result["source"] = dataset.source
    if dataset.data_source_id:
        result["data_source_id"] = dataset.data_source_id
    if dataset.description:
        result["description"] = dataset.description
    if dataset.synonyms:
        result["synonyms"] = dataset.synonyms
    return result


def _serialize_metric(metric: OsiMetric) -> dict[str, Any]:
    """Serialize a single metric to dict for YAML output."""
    result: dict[str, Any] = {
        "name": metric.name,
        "description": metric.description,
        "expression": {"dialects": [{"dialect": d.dialect, "expression": d.expression} for d in metric.expression]},
    }

    ai_ctx = _serialize_ai_context(metric.ai_context) if metric.ai_context else {}
    if ai_ctx:
        result["ai_context"] = ai_ctx

    data = _serialize_extension_data(metric.custom_extensions) if metric.custom_extensions else {}
    if data:
        result["custom_extensions"] = [{"vendor_name": OSI_VENDOR_NAME, "data": data}]

    return result


def _serialize_ai_context(ai_context: OsiAiContext) -> dict[str, Any]:
    """Serialize a metric's AI context to dict, keeping only the populated fields."""
    ai_ctx: dict[str, Any] = {}
    if ai_context.synonyms:
        ai_ctx["synonyms"] = ai_context.synonyms
    if ai_context.instructions:
        ai_ctx["instructions"] = ai_context.instructions
    if ai_context.examples:
        ai_ctx["examples"] = ai_context.examples
    return ai_ctx


# OsiCustomExtension fields, in output order; each is emitted under its own name when populated.
_EXTENSION_DATA_FIELDS = (
    "data_source_id",
    "source_table",
    "unit",
    "return_type",
    "time_dimension",
    "ontology_concepts",
    "defined_by",
    "effective_from",
    "fragment",
    # Left out when there is no label, so exports of unlabelled metrics do not change.
    "label",
)


def _serialize_extension_data(ext: OsiCustomExtension) -> dict[str, Any]:
    """Serialize a metric's COA vendor extension data to dict, keeping only the populated fields."""
    data: dict[str, Any] = {}
    for field_name in _EXTENSION_DATA_FIELDS:
        value = getattr(ext, field_name)
        if value:
            data[field_name] = value
    return data

# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Constraint config models + SHACL compiler.

The ConstraintConfig is the structured intermediate representation between
human-reviewable constraints and SHACL Turtle output. Three sources feed it:
  - db_constraint: auto-generated from CatalogTable during induction
  - llm_inferred: LLM proposes semantic rules from ontology context
  - user_added: manual NL rules typed by the user
"""

import logging
import re
from enum import StrEnum

import structlog
from coa_common.shacl.safety import check_pattern, screen_shapes_graph, screen_shapes_turtle
from pydantic import BaseModel
from rdflib import XSD, BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF

# Reuse the canonical SQL→XSD map + naming helpers rather than redefining them
# (they lived in 3+ places). ``base.py`` owns the authoritative copies.
from coa_ontology.inducer.services.data_catalog import parse_referred_column, parse_referred_schema
from coa_ontology.inducer.strategies.base import ambiguous_target_names as _ambiguous_target_names
from coa_ontology.inducer.strategies.base import camel_names_for as _camel_names_for
from coa_ontology.inducer.strategies.base import composite_fk_anchors as _composite_fk_anchors
from coa_ontology.inducer.strategies.base import composite_fk_columns as _composite_fk_columns
from coa_ontology.inducer.strategies.base import fk_edge_allowed as _fk_edge_allowed
from coa_ontology.inducer.strategies.base import fk_property_local_name as _fk_property_local_name
from coa_ontology.inducer.strategies.base import fk_property_qualifiers as _fk_property_qualifiers
from coa_ontology.inducer.strategies.base import pascal_names_for as _pascal_names_for
from coa_ontology.inducer.strategies.base import reference_index as _reference_index
from coa_ontology.inducer.strategies.base import (
    resolve_fk_target_identity as _resolve_fk_target_identity,
)
from coa_ontology.inducer.strategies.base import simple_fk_constraints as _simple_fk_constraints
from coa_ontology.inducer.strategies.base import table_identity as _table_identity
from coa_ontology.inducer.strategies.base import xsd_for_column as _xsd_for_column

SH = Namespace("http://www.w3.org/ns/shacl#")

logger = structlog.get_logger(__name__)
# The FK-target degrade warning is asserted by the R2RML spec-compliance suite
# via caplog, which only captures stdlib logging records (see the sibling
# base._parent_tmap test). Emit that one event through a stdlib logger — same
# event name + extra fields as base.py — so the contract test can see it.
_stdlib_log = logging.getLogger(__name__)


# ── Data models ───────────────────────────────────────────────────────────


class ConstraintType(StrEnum):
    """Kind of property constraint.

    Must cover the FULL vocabulary the LLM inference prompt emits (see
    nl_generator._INFER_SYSTEM), not just the SHACL-compilable subset — the
    LLM legitimately returns ``temporal``/``enum``/``cross_field`` and they
    must validate.

    Three tiers, NOT two (an earlier version of this docstring wrongly called
    ``enum`` advisory while ``compile_to_shacl`` was compiling it):
      * value CONSTRAINTS compiled by ``compile_to_shacl`` — required, unique,
        positive, reference, datatype, pattern, **enum**;
      * RULES compiled by ``compile_rules_to_shacl`` — temporal, cross_field,
        but ONLY with a recognized ``operator`` + ``other_property`` IRI;
      * genuinely ADVISORY — ``custom``, plus any temporal/cross_field whose
        params are under-specified (downgraded to ``custom`` on ingest).

    "Advisory" means the compiler emits nothing, so nothing is ever checked.
    The UI must say so (``isEnforceable`` in ConstraintPanel.tsx); a steward
    turns advisory intent into enforcement via the rules paste box.
    """

    # SHACL-compilable (structural)
    REQUIRED = "required"
    UNIQUE = "unique"
    POSITIVE = "positive"
    REFERENCE = "reference"
    DATATYPE = "datatype"
    PATTERN = "pattern"
    # Compiled to sh:in by compile_to_shacl -- an allowed-value set is decidable
    # from a single projected value, so it is a value CONSTRAINT, not a rule.
    ENUM = "enum"
    # Value CONSTRAINTS compiled by compile_to_shacl . Each is
    # decidable from a single projected value, so they sit beside enum/positive
    # in the value-constraint tier -- NOT the rules compiler:
    #   RANGE_MIN -> sh:minInclusive ; params {"min_inclusive": <num>}
    #   RANGE_MAX -> sh:maxInclusive ; params {"max_inclusive": <num>}
    #   HAS_VALUE -> sh:hasValue     ; params {"value": <literal>, "datatype"?: <xsd iri>}
    RANGE_MIN = "range_min"
    RANGE_MAX = "range_max"
    HAS_VALUE = "has_value"
    # Compiled to sh:sparql by compile_rules_to_shacl, but ONLY when params carry
    # a recognized `operator` plus an `other_property` IRI; under-specified ones
    # stay advisory (nl_generator downgrades those to CUSTOM on ingest).
    TEMPORAL = "temporal"
    CROSS_FIELD = "cross_field"
    # Never compiled: free-text domain intent, advisory metadata only. A steward
    # makes it real via the custom_rules_turtle paste box.
    CUSTOM = "custom"


class ConstraintSource(StrEnum):
    """Where a constraint came from."""

    DB_CONSTRAINT = "db_constraint"  # auto-generated from CatalogTable during induction
    LLM_INFERRED = "llm_inferred"  # LLM-proposed semantic rule
    USER_ADDED = "user_added"  # manual NL rule typed by the user


class PropertyConstraint(BaseModel):
    """A single constraint on one property of a class (its type, source, and params)."""

    property_path: str
    property_name: str
    constraint_type: ConstraintType
    enabled: bool = True
    params: dict = {}
    source: ConstraintSource
    description: str


class ClassConstraints(BaseModel):
    """All property constraints that apply to a single ontology class."""

    class_uri: str
    class_name: str
    constraints: list[PropertyConstraint]


class ConstraintConfig(BaseModel):
    """The full set of class constraints for an ontology, prior to SHACL compilation."""

    classes: list[ClassConstraints]


# ── Config generation from DB constraints ─────────────────────────────────


def _fk_target_tuple(ref: str, target_datasource_id: str | None) -> tuple[str, str | None, str | None, str]:
    """``(target table, target datasource id, target column, named schema or "")`` of one FK reference."""
    target_name, target_col = parse_referred_column(ref)
    return target_name, target_datasource_id, target_col, parse_referred_schema(ref)


def generate_config_from_db(tables, uri_prefix: str) -> ConstraintConfig:
    """Produce a ConstraintConfig from CatalogTable constraints (deterministic)."""
    ns_str = uri_prefix
    classes: list[ClassConstraints] = []

    # Same collision-resolved local names the ontology and R2RML builders mint,
    # so the shapes target the classes/properties that actually exist.
    pascal_by_id = _pascal_names_for(tables)
    camel_by_id = {i: p[0].lower() + p[1:] if p else p for i, p in pascal_by_id.items()}
    ref_index = _reference_index(tables)
    ambiguous_names = _ambiguous_target_names(tables)

    for table in tables:
        identity = _table_identity(table)
        class_uri = f"{ns_str}{pascal_by_id[identity]}"
        constraints: list[PropertyConstraint] = []

        pk_cols: set[str] = set()
        unique_cols: set[str] = set()
        # column -> the FK targets it carries: (target table name, target datasource id,
        # target column, schema the reference names or "").
        # EVERY gate-passing single-column FK, through the same
        # selection the ontology and the mapping use, so the shape asserts
        # sh:class on exactly the properties those two artifacts made references —
        # and nothing on a withheld (pending/rejected) relationship.
        fk_targets: dict[str, list[tuple[str, str | None, str | None, str]]] = {}

        if table.tableConstraints:
            for tc in table.tableConstraints:
                if tc.constraintType == "PRIMARY_KEY" and tc.columns:
                    pk_cols.update(tc.columns)
                elif tc.constraintType == "UNIQUE" and tc.columns and len(tc.columns) == 1:
                    unique_cols.update(tc.columns)

            # Composite FKs: only the anchor column carries the relationship (the
            # mapping emits one Referencing Object Map per anchor, R2RML §7.5).
            # Absorbed and malformed-FK columns are literals, so they must NOT get a
            # target_class. composite_fk_columns marks a malformed FK's columns with
            # "" — those are relationship-free too, and must not be resurrected here.
            absorbed = _composite_fk_columns(table)
            for anchor_col, tc in _composite_fk_anchors(table).items():
                # composite_fk_anchors only yields usable FKs, which by definition
                # have referredColumns; the guard is for the type checker.
                if not tc.referredColumns:
                    continue
                if not _fk_edge_allowed(tc.relationshipType, tc.reviewStatus):
                    continue
                fk_targets[anchor_col] = [_fk_target_tuple(tc.referredColumns[0], tc.targetDatasourceId)]
            for col in table.columns:
                if col.name in absorbed or col.name in fk_targets:
                    continue
                simple = _simple_fk_constraints(table, col.name)
                if simple:
                    fk_targets[col.name] = [
                        _fk_target_tuple(tc.referredColumns[0], tc.targetDatasourceId)  # type: ignore[index]
                        for tc in simple
                    ]

        column_locals = _camel_names_for(table)

        for col in table.columns:
            base_local = f"{camel_by_id[identity]}_{column_locals[col.name]}"
            is_pk = col.name in pk_cols
            is_not_null = col.constraint in ("NOT_NULL", "PRIMARY_KEY") or is_pk
            is_unique = col.constraint in ("UNIQUE", "PRIMARY_KEY") or col.name in unique_cols or is_pk

            # Resolve each FK target through the shared index so the shape targets
            # the same class the ontology declared and the mapping joins to. An
            # ambiguous bare name resolves to nothing and THAT relationship is
            # dropped here exactly as the other two artifacts drop it; when none
            # resolve the column falls through to the datatype constraint.
            resolved: list[
                tuple[str, str, str, str | None, str | None]
            ] = []  # (class IRI, target local, target name, target column, target ds)
            for fk_target_name, target_ds, target_col, target_schema in fk_targets.get(col.name, []):
                target_local: str | None = None
                # The relationship's targetDatasourceId goes to the SAME resolver the
                # ontology and the mapping use, so sh:class names the table they do
                # (and nothing when several same-named tables sit in that datasource).
                target_id = _resolve_fk_target_identity(table, fk_target_name, ref_index, target_ds, target_schema)
                if target_id in pascal_by_id:
                    target_local = pascal_by_id[target_id]
                elif fk_target_name in ambiguous_names:
                    # Ambiguous bare target: no single class to assert sh:class
                    # against — the column falls through to the datatype
                    # constraint, matching the ontology and the mapping.
                    target_local = None
                else:
                    # Genuinely outside this run: the target table is not
                    # minted this run (or, for a schema-qualified reference, not in
                    # the schema it names; see ``resolve_fk_target_identity``).
                    # A sh:class pointing at a bare ind:<Target>
                    # that is never declared asserts a class-typed reference the
                    # mapping emits as a literal — a false-positive violation on
                    # every row. Degrade to the datatype constraint, mirroring the
                    # ontology's range and the R2RML parentTriplesMap.
                    _stdlib_log.warning(
                        "fk_target_out_of_run_degraded_to_literal",
                        extra={"referrer": table.name, "target": fk_target_name, "schema": target_schema},
                    )
                    target_local = None
                if target_local is not None:
                    resolved.append((f"{ns_str}{target_local}", target_local, fk_target_name, target_col, target_ds))

            # One property per relationship (qualified only when the column carries
            # several) — the same names the ontology mints and the mapping predicates.
            qualifiers = _fk_property_qualifiers(
                [(local, target_col, target_ds) for _, local, _, target_col, target_ds in resolved]
            )
            properties: list[tuple[str, str | None, str | None]] = (
                [
                    (f"{ns_str}{_fk_property_local_name(base_local, qualifier)}", cls, name)
                    for (cls, _, name, _, _), qualifier in zip(resolved, qualifiers, strict=True)
                ]
                if resolved
                else [(f"{ns_str}{base_local}", None, None)]
            )

            for prop_path, ref_class, ref_name in properties:
                if is_not_null:
                    constraints.append(
                        PropertyConstraint(
                            property_path=prop_path,
                            property_name=col.name,
                            constraint_type=ConstraintType.REQUIRED,
                            source=ConstraintSource.DB_CONSTRAINT,
                            description=f"{col.name} is required" + (" (primary key)" if is_pk else " (NOT NULL)"),
                        )
                    )

                if is_unique:
                    constraints.append(
                        PropertyConstraint(
                            property_path=prop_path,
                            property_name=col.name,
                            constraint_type=ConstraintType.UNIQUE,
                            source=ConstraintSource.DB_CONSTRAINT,
                            description=f"{col.name} must be unique" + (" (primary key)" if is_pk else ""),
                        )
                    )

                if ref_class is not None:
                    constraints.append(
                        PropertyConstraint(
                            property_path=prop_path,
                            property_name=col.name,
                            constraint_type=ConstraintType.REFERENCE,
                            params={"target_class": ref_class},
                            source=ConstraintSource.DB_CONSTRAINT,
                            description=f"{col.name} must reference a valid {ref_name}",
                        )
                    )
                else:
                    # Name-AWARE datatype: MUST match the rr:datatype that build_r2rml
                    # emits for this column (base.py uses xsd_for_column at every
                    # rr:datatype site). If sh:datatype were derived name-BLIND here,
                    # a numerically-named text column (total_amount, rate, score, ...)
                    # would carry sh:datatype xsd:string while the row literal is typed
                    # xsd:decimal, so DatatypeConstraintComponent would flag every
                    # conforming row. Keeping both halves on xsd_for_column keeps them
                    # in lock-step.
                    xsd_type = str(_xsd_for_column(col.dataType, col.name))
                    constraints.append(
                        PropertyConstraint(
                            property_path=prop_path,
                            property_name=col.name,
                            constraint_type=ConstraintType.DATATYPE,
                            params={"xsd_type": xsd_type},
                            source=ConstraintSource.DB_CONSTRAINT,
                            description=f"{col.name} must be {col.dataType}",
                        )
                    )

        if constraints:
            classes.append(ClassConstraints(class_uri=class_uri, class_name=table.name, constraints=constraints))

    return ConstraintConfig(classes=classes)


# ── SHACL compilation ─────────────────────────────────────────────────────


def _numeric_enum_tokens(members: list) -> list[str] | None:
    """Return canonical numeric SPARQL tokens if EVERY member is numeric, else None.

    A numeric enum cannot be expressed as ``sh:in``. pyshacl's
    ``sh:in`` uses TERM (lexical+datatype) equality, so an allowed ``2`` never
    matches a row literal serialized as ``"2"^^xsd:decimal`` (or ``"2.0"``).
    ``sh:hasValue`` and SPARQL ``IN(...)`` share the same defect (rdflib's ``IN``
    does not do value-space comparison for xsd:decimal). The only operator that
    compares in value space across integer/decimal is ``=`` / ``!=``. So when all
    members are numeric we emit a ``sh:sparql`` ``!=``-chain instead (see the ENUM
    branch). Returns the members as validated numeric literal tokens (safe to
    interpolate into SPARQL — each is re-parsed through ``float`` so no arbitrary
    string can reach the query), or ``None`` when any member is non-numeric (the
    dominant string-enum case keeps ``sh:in``).
    """
    if not members:
        return None
    tokens: list[str] = []
    for m in members:
        if isinstance(m, bool):  # bool is a subclass of int; not a numeric enum value
            return None
        try:
            f = float(str(m).strip())
        except (TypeError, ValueError):
            return None
        if f != f or f in (float("inf"), float("-inf")):  # reject NaN/inf
            return None
        # Canonical token: keep an integral value integral (2.0 -> "2"), else the
        # decimal lexical. Either form compares correctly under SPARQL numeric '='.
        tokens.append(str(int(f)) if f.is_integer() else repr(f))
    return tokens


def _rdf_list(g: Graph, members: list) -> BNode:
    """Build an RDF collection (rdf:first/rdf:rest/rdf:nil) and return its head.

    Used to emit ``sh:in`` value lists. The sole caller guards a non-empty
    ``members``, so the head is always a fresh blank node.
    """
    head: BNode = BNode()
    node: BNode = head
    for i, m in enumerate(members):
        g.add((node, RDF.first, m))
        if i < len(members) - 1:
            nxt = BNode()
            g.add((node, RDF.rest, nxt))
            node = nxt
        else:
            g.add((node, RDF.rest, RDF.nil))
    return head


def compile_to_shacl(config: ConstraintConfig, uri_prefix: str, custom_turtle: str | None = None) -> str:
    """Compile a ConstraintConfig into SHACL Turtle.

    Only enabled constraints are included. Custom turtle is appended verbatim.
    """
    g = Graph()
    ns = Namespace(uri_prefix)
    g.bind("sh", SH)
    g.bind("ind", ns)
    g.bind("xsd", XSD)

    for cls in config.classes:
        # Guard every interpolated IRI (mirrors compile_rules_to_shacl): a
        # malformed class_uri/property_path/target_class/xsd_type from a
        # user-edited config would otherwise make g.serialize() raise — a 500 at
        # the /compile-constraints preview and a silent whole-artifact no-write
        # at accept time. Skip the offending item (leave advisory) instead.
        if not _is_valid_iri(cls.class_uri):
            logger.warning("shacl_compile_skip_invalid_class_uri", class_uri=cls.class_uri)
            continue
        shape_uri = URIRef(cls.class_uri + "Shape")
        class_uri = URIRef(cls.class_uri)

        g.add((shape_uri, RDF.type, SH.NodeShape))
        g.add((shape_uri, SH.targetClass, class_uri))

        for pc in cls.constraints:
            if not pc.enabled:
                continue

            if not _is_valid_iri(pc.property_path):
                logger.warning(
                    "shacl_compile_skip_invalid_property_path",
                    property_path=pc.property_path,
                )
                continue

            prop_uri = URIRef(pc.property_path)
            prop_shape = BNode()
            g.add((shape_uri, SH.property, prop_shape))
            g.add((prop_shape, SH.path, prop_uri))
            g.add((prop_shape, SH.name, Literal(pc.property_name)))

            if pc.constraint_type == ConstraintType.REQUIRED:
                g.add((prop_shape, SH.minCount, Literal(1)))
            elif pc.constraint_type == ConstraintType.UNIQUE:
                g.add((prop_shape, SH.maxCount, Literal(1)))
            elif pc.constraint_type == ConstraintType.POSITIVE:
                min_val = pc.params.get("min_exclusive", 0)
                g.add((prop_shape, SH.minExclusive, Literal(min_val)))
            elif pc.constraint_type == ConstraintType.REFERENCE:
                target = pc.params.get("target_class")
                if target and _is_valid_iri(target):
                    g.add((prop_shape, SH.nodeKind, SH.IRI))
                    g.add((prop_shape, SH["class"], URIRef(target)))
                elif target:
                    logger.warning("shacl_compile_skip_invalid_target_class", target_class=target)
            elif pc.constraint_type == ConstraintType.DATATYPE:
                xsd_type = pc.params.get("xsd_type")
                if xsd_type and _is_valid_iri(xsd_type):
                    g.add((prop_shape, SH.datatype, URIRef(xsd_type)))
                elif xsd_type:
                    logger.warning("shacl_compile_skip_invalid_xsd_type", xsd_type=xsd_type)
            elif pc.constraint_type == ConstraintType.PATTERN:
                pattern = pc.params.get("regex")
                if pattern:
                    # Rules are pattern-checked when created, updated or imported;
                    # one stored before that check (or edited outside the API)
                    # that RE2 cannot run is skipped here rather than shipped in a
                    # shape serve would refuse to load. Publish reports the skip.
                    if check_pattern(pattern) is None:
                        g.add((prop_shape, SH.pattern, Literal(pattern)))
                    else:
                        logger.warning(
                            "shacl_compile_skip_invalid_pattern",
                            property=pc.property_name,
                        )
            elif pc.constraint_type == ConstraintType.ENUM:
                # The nl_generator prompt instructs the LLM to emit enum
                # members under the key "values" (see nl_generator.py), but this
                # compiler historically read "allowed_values" — so every inferred
                # enum produced an EMPTY sh:in and validated nothing. Accept both,
                # preferring the prompt's "values" and falling back to the legacy
                # "allowed_values" for any rule persisted under the old key.
                allowed = pc.params.get("values")
                if allowed is None:
                    allowed = pc.params.get("allowed_values")
                if allowed:
                    # Sh:in uses pyshacl TERM (lexical+datatype)
                    # equality. For a STRING enum both the member and the row
                    # literal are xsd:string, so sh:in is correct and cheap — keep
                    # it. For a NUMERIC enum, the datatype fix makes the row
                    # literal xsd:decimal/integer and Turtle canonicalizes members
                    # ("2" -> "2.0"), so NO xsd:string or xsd:decimal sh:in member
                    # ever term-matches "2"^^xsd:decimal (sh:hasValue and SPARQL
                    # IN(...) share the defect). Emit a sh:sparql "!=" chain, the
                    # one operator that compares in value space across
                    # integer/decimal, so an allowed 2 matches a row 2 / 2.0 / 2.00.
                    numeric = _numeric_enum_tokens(list(allowed))
                    if numeric is not None:
                        # Violation = the value differs (numeric '=') from EVERY
                        # allowed member. Tokens are re-parsed floats, never raw
                        # user strings, so nothing injectable reaches the query.
                        conds = " && ".join(f"?value != {tok}" for tok in numeric)
                        query = f"SELECT $this ?value WHERE {{ $this {prop_uri.n3()} ?value . FILTER({conds}) }}"
                        sparql_node = BNode()
                        g.add((prop_shape, SH.sparql, sparql_node))
                        g.add((sparql_node, SH.select, Literal(query)))
                        g.add(
                            (
                                sparql_node,
                                SH.message,
                                Literal(f"{pc.property_name} is not one of the allowed values"),
                            )
                        )
                    else:
                        members = [Literal(str(v), datatype=XSD.string) for v in allowed]
                        g.add((prop_shape, SH["in"], _rdf_list(g, members)))
            elif pc.constraint_type == ConstraintType.RANGE_MIN:
                # sh:minInclusive (value >= bound). A lower bound is
                # decidable from a single projected value, so it is a value
                # constraint. Validate the bound is numeric before emitting;
                # a bad/missing param is logged + skipped (parity with PATTERN /
                # DATATYPE) rather than crashing the whole compile.
                bound = pc.params.get("min_inclusive")
                if isinstance(bound, (int, float)) and not isinstance(bound, bool):
                    g.add((prop_shape, SH.minInclusive, Literal(bound)))
                else:
                    logger.warning(
                        "shacl_compile_skip_invalid_min_inclusive",
                        property=pc.property_name,
                        value=bound,
                    )
            elif pc.constraint_type == ConstraintType.RANGE_MAX:
                # sh:maxInclusive (value <= bound), mirrors RANGE_MIN.
                bound = pc.params.get("max_inclusive")
                if isinstance(bound, (int, float)) and not isinstance(bound, bool):
                    g.add((prop_shape, SH.maxInclusive, Literal(bound)))
                else:
                    logger.warning(
                        "shacl_compile_skip_invalid_max_inclusive",
                        property=pc.property_name,
                        value=bound,
                    )
            elif pc.constraint_type == ConstraintType.HAS_VALUE:
                # sh:hasValue (the property MUST carry exactly this value).
                # An optional `datatype` (validated as an absolute IRI, like the
                # DATATYPE branch) types the literal; otherwise rdflib infers it.
                # A missing `value` key is logged + skipped, never a KeyError.
                if "value" in pc.params:
                    dt = pc.params.get("datatype")
                    lit = (
                        Literal(pc.params["value"], datatype=URIRef(dt))
                        if dt and _is_valid_iri(dt)
                        else Literal(pc.params["value"])
                    )
                    g.add((prop_shape, SH.hasValue, lit))
                else:
                    logger.warning(
                        "shacl_compile_skip_missing_has_value",
                        property=pc.property_name,
                    )

    result = g.serialize(format="turtle")

    if custom_turtle and custom_turtle.strip():
        # Parse-validate and screen the COMBINED document before appending: the
        # paste may rely on prefixes declared in the generated half, and it is the
        # combined artifact that serve must be able to load (and re-screens).
        combined = Graph()
        try:
            combined.parse(data=result + "\n\n" + custom_turtle.strip() + "\n", format="turtle")
        except Exception as e:
            raise ValueError(f"custom_turtle is not valid Turtle: {e}") from e
        screen_shapes_graph(combined)
        result += "\n\n# ── Custom shapes (user-supplied) ──\n" + custom_turtle.strip() + "\n"

    return result


# ── SHACL-AF rules compilation (cross-field / temporal) ───────────────────

# SPARQL comparison operator for each structured rule operator. Both temporal and
# cross_field rules compare THIS node's property to ANOTHER property on the same
# node; the operator names match SHACL's sh:lessThan family for familiarity.
_RULE_SPARQL_OP = {
    "lessThan": "<",
    "lessThanOrEquals": "<=",
    "greaterThan": ">",
    "greaterThanOrEquals": ">=",
    "equals": "=",
    "notEquals": "!=",
}


# A property reference is interpolated into a ``sh:sparql`` SELECT as ``<{iri}>``.
# Only accept a well-formed absolute IRI so a malformed or adversarial value can
# neither break out of the ``<...>`` delimiter (SPARQL-injection hygiene) nor
# silently emit a rule that fails to parse at serve time. Deliberately strict: no
# spaces, angle brackets, quotes, braces or control chars, and a scheme prefix.
_ABSOLUTE_IRI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:[^\s<>\"{}|\\^`]+$")


def _is_valid_iri(value: object) -> bool:
    """True when ``value`` is a well-formed absolute IRI safe to embed in ``<...>``."""
    return isinstance(value, str) and bool(_ABSOLUTE_IRI_RE.match(value))


def screen_custom_sparql_paste(turtle: str) -> None:
    """Refuse a pasted SHACL document that uses anything outside the rule allowlist.

    Delegates to the shared allowlist screen (``coa_common.shacl.safety``), the
    same one serve applies when it loads a published artifact: SHACL Core, plain
    ``sh:sparql`` constraints and ``sh:SPARQLRule`` (CONSTRUCT) / ``sh:TripleRule``
    only, every embedded query parsed and its algebra checked, and every pattern
    checked with RE2. Raises ``ValueError`` with a readable reason. Invalid Turtle
    also raises ``ValueError``. No-op for empty input.
    """
    if not turtle or not turtle.strip():
        return
    screen_shapes_turtle(turtle)


def compile_rules_to_shacl(config: ConstraintConfig, uri_prefix: str, custom_rules_turtle: str | None = None) -> str:
    """Compile the *rule* constraint types into a SHACL-AF rules Turtle graph.

    ``temporal`` and ``cross_field`` rules compare one property of a node to
    ANOTHER property of the same node — logic a single property-shape cannot
    express — so they are emitted as **``sh:sparql`` constraints** (a SHACL-AF
    feature; the serve ``shacl_rules`` plugin runs pyshacl with ``advanced=True``
    which evaluates them). Each needs STRUCTURED operands in ``params``:

        {"other_property": "<property_uri>", "operator": "lessThan"}

    (``operator`` ∈ lessThan/lessThanOrEquals/greaterThan/greaterThanOrEquals/
    equals/notEquals). A rule whose params lack a recognized operator + other
    property is **skipped** (it stays advisory) rather than guessed — free-text
    ``custom`` rules and under-specified temporal/cross_field rules are NOT
    fabricated into SPARQL.

    ``custom_rules_turtle`` is steward-authored SHACL-AF Turtle (``sh:sparql``
    CHECK constraints and/or ``sh:rule`` inference rules) appended verbatim,
    mirroring ``compile_to_shacl``'s ``custom_turtle``. Unlike that one it is
    **parse-validated first**: a syntactically invalid paste RAISES so the
    preview endpoint can answer 400. (The accept-time caller keeps its
    best-effort contract by catching, so a bad paste cannot strand an accept.)
    ``sh:rule`` is passed through unchanged — the compiler never GENERATES a
    ``sh:rule`` from structured params; inference rules enter only by paste.

    Returns an empty string only when there is nothing at all to publish (no
    compilable rule AND no custom paste), so the producer writes no
    ``rules_shacl.ttl``. A custom paste alone is enough to emit the artifact.
    """
    g = Graph()
    ns = Namespace(uri_prefix)
    g.bind("sh", SH)
    g.bind("ind", ns)
    g.bind("xsd", XSD)

    emitted = 0
    for cls in config.classes:
        shape_uri = URIRef(cls.class_uri + "RuleShape")
        class_uri = URIRef(cls.class_uri)
        shape_added = False

        for pc in cls.constraints:
            if not pc.enabled:
                continue
            if pc.constraint_type not in (ConstraintType.TEMPORAL, ConstraintType.CROSS_FIELD):
                continue
            other = pc.params.get("other_property")
            op = pc.params.get("operator")
            sparql_op = _RULE_SPARQL_OP.get(op) if op else None
            if not other or sparql_op is None:
                # Under-specified: leave advisory, do not fabricate a rule.
                continue
            # Both property references are interpolated into a sh:sparql SELECT as
            # <iri>; reject anything that is not a well-formed absolute IRI so a
            # malformed/adversarial value cannot break out of the delimiter or emit
            # a rule that fails to parse at serve time. Skip → stays advisory.
            this_p = pc.property_path
            if not _is_valid_iri(this_p) or not _is_valid_iri(other):
                continue

            if not shape_added:
                g.add((shape_uri, RDF.type, SH.NodeShape))
                g.add((shape_uri, SH.targetClass, class_uri))
                shape_added = True

            # A SPARQL constraint reporting the node as a violation when the
            # comparison FAILS. By default both properties bind off $this (same
            # node); the constraint flags nodes where NOT (this_p op other).
            #
            # When params carry an `other_subject_path` (a validated
            # absolute IRI), the compared `other` property lives on a RELATED
            # node reached by ONE property hop from $this, not on $this itself —
            # e.g. a request's permittedUse vs its trust's permitsTuition. The
            # SELECT then hops one edge ($this -hop-> ?other_node) before reading
            # `other`. A malformed/relative hop is rejected (stays advisory),
            # never fabricated into a broken/injected SELECT. Still a plain
            # read-only SELECT, one hop longer — the SERVICE/UPDATE denylist
            # screen and read-only contract are unchanged (no new attack surface).
            hop = pc.params.get("other_subject_path")
            if hop is not None:
                if not _is_valid_iri(hop):
                    # Under-specified / adversarial hop: leave advisory.
                    continue
                select = (
                    "SELECT $this ?value WHERE { "
                    f"$this <{this_p}> ?value . "
                    f"$this <{hop}> ?other_node . "
                    f"?other_node <{other}> ?other . "
                    f"FILTER (!(?value {sparql_op} ?other)) }}"
                )
            else:
                select = (
                    "SELECT $this ?value WHERE { "
                    f"$this <{this_p}> ?value . "
                    f"$this <{other}> ?other . "
                    f"FILTER (!(?value {sparql_op} ?other)) }}"
                )
            constraint = BNode()
            g.add((shape_uri, SH.sparql, constraint))
            g.add((constraint, SH.message, Literal(pc.description or f"{pc.property_name}: rule violated")))
            g.add((constraint, SH.select, Literal(select)))
            g.add((constraint, SH.prefixes, ns[""]))
            emitted += 1

    # Parse-validate the paste BEFORE deciding what to emit, so an invalid paste
    # fails loudly (preview → 400) instead of publishing a rules artifact that
    # pyshacl would reject at query time. Validated as a standalone graph: the
    # compiled rules above are already well-formed by construction.
    custom = (custom_rules_turtle or "").strip()
    if custom:
        # Write-boundary screen (raises ValueError for invalid Turtle too).
        screen_custom_sparql_paste(custom)

    if emitted == 0 and not custom:
        return ""

    result = g.serialize(format="turtle") if emitted else ""
    if custom:
        result += "\n\n# ── Custom rules (user-supplied) ──\n" + custom + "\n"
    return result

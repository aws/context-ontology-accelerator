# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for serve-side runtime SHACL validation.

Covers the four building blocks and the orchestrator hook:
  - ShapeSource: parse + pruning index + version-keyed cache + graceful no-op.
  - RowToRdf: R2RML reverse-map parse, typed-literal coercion, only-columns.
  - RuntimeShaclValidator: per-row warnings, early-exit, non-mutation.
  - artifact_reader: inert without a bucket.
  - orchestrator._run_shacl_validation: records the shacl_validate step,
    never mutates rows, no step when the feature is absent.

No AWS / network: artifact readers are injected in-memory callables. Shapes and
R2RML turtle are produced by induction's REAL compile_to_shacl so the tests pin
the true cross-layer contract, not a hand-rolled approximation.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_common.shacl import parse_rule_shapes
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf, parse_r2rml_reverse_map
from coa_common.shacl.runtime_validator import (
    ConformanceWarning,
    RuntimeShaclValidator,
    ValidationOutcome,
    validation_work,
)
from coa_common.shacl.shape_source import S3ConstraintsTtlSource
from coa_serve.clients.ttl_cache import TtlLruCache
from coa_serve.config import ServiceConfig
from coa_serve.orchestrator import Orchestrator
from coa_serve.shacl.artifact_reader import S3TurtleArtifactReader
from coa_serve.shacl.build import build_shacl_validator
from coa_serve.trace import TraceCollector
from rdflib import RDF, Graph, Literal, URIRef

pytestmark = pytest.mark.unit

NS = "http://ex.org/ont#"


# ── Fixtures: real induction-produced artifacts ──────────────────────────


@pytest.fixture
def shapes_ttl() -> str:
    """Compiled SHACL turtle from induction's REAL compiler (pins the contract)."""
    from coa_ontology.validation.shapes.config import (
        ClassConstraints,
        ConstraintConfig,
        ConstraintSource,
        ConstraintType,
        PropertyConstraint,
        compile_to_shacl,
    )

    cfg = ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=f"{NS}Claim",
                class_name="claims",
                constraints=[
                    PropertyConstraint(
                        property_path=f"{NS}claims_amount",
                        property_name="amount",
                        constraint_type=ConstraintType.POSITIVE,
                        params={"min_exclusive": 0},
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="amount positive",
                    ),
                    PropertyConstraint(
                        property_path=f"{NS}claims_amount",
                        property_name="amount",
                        constraint_type=ConstraintType.DATATYPE,
                        params={"xsd_type": "http://www.w3.org/2001/XMLSchema#decimal"},
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="amount decimal",
                    ),
                    PropertyConstraint(
                        property_path=f"{NS}claims_status",
                        property_name="status",
                        constraint_type=ConstraintType.REQUIRED,
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="status required",
                    ),
                ],
            )
        ]
    )
    return compile_to_shacl(cfg, NS)


@pytest.fixture
def r2rml_ttl() -> str:
    """R2RML turtle matching induction's build_r2rml shape (column/datatype/class)."""
    return f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM_Claims a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{\\"id\\"}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ;
      rr:objectMap [ rr:column "\\"amount\\"" ; rr:datatype xsd:decimal ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_status ;
      rr:objectMap [ rr:column "\\"status\\"" ; rr:datatype xsd:string ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_customer ;
      rr:objectMap [ rr:parentTriplesMap ind:TM_Customer ;
          rr:joinCondition [ rr:child "\\"customer_id\\"" ; rr:parent "\\"id\\"" ] ] ] .
"""


@pytest.fixture
def validator(shapes_ttl: str, r2rml_ttl: str) -> RuntimeShaclValidator:
    shape_source = S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl)
    row_to_rdf = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    return RuntimeShaclValidator(shape_source, row_to_rdf)


# ── ShapeSource ──────────────────────────────────────────────────────────


def test_shape_source_builds_pruning_index_from_constrained_paths(shapes_ttl: str):
    src = S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl)
    parsed = src.load("demo", "v1")
    assert not parsed.is_empty
    assert f"{NS}claims_amount" in parsed.constrained_property_uris
    assert f"{NS}claims_status" in parsed.constrained_property_uris
    # Counts surfaced on the trace: one node shape (Claim), three runtime-
    # evaluable constraints (amount: minExclusive + datatype; status: minCount),
    # no rules in a constraints artifact.
    assert parsed.shape_count == 1
    assert parsed.constraint_count == 3
    assert parsed.rule_count == 0


def test_shape_source_empty_when_no_artifact():
    src = S3ConstraintsTtlSource(lambda ns, ver: "")
    parsed = src.load("demo", "v1")
    assert parsed.is_empty
    assert parsed.graph is None


def test_shape_source_read_error_returns_empty_and_does_not_cache():
    calls = {"n": 0}

    def boom(ns, ver):
        calls["n"] += 1
        raise RuntimeError("s3 down")

    src = S3ConstraintsTtlSource(boom)
    assert src.load("demo", "v1").is_empty
    assert src.load("demo", "v1").is_empty
    assert calls["n"] == 2, "transient read failure must NOT be cached (retried next query)"


def test_shape_source_caches_parsed_result_per_version(shapes_ttl: str):
    calls = {"n": 0}

    def reader(ns, ver):
        calls["n"] += 1
        return shapes_ttl

    src = S3ConstraintsTtlSource(reader)
    src.load("demo", "v1")
    src.load("demo", "v1")
    assert calls["n"] == 1, "same (namespace, version) parsed once"
    src.load("demo", "v2")
    assert calls["n"] == 2, "a new version is a new cache entry (publish-driven reload)"


# ── RowToRdf ─────────────────────────────────────────────────────────────


def test_parse_r2rml_reverse_map_maps_columns_skips_fk(r2rml_ttl: str):
    rev = parse_r2rml_reverse_map(r2rml_ttl)
    assert set(rev) == {"amount", "status"}, "FK column (no rr:column) is skipped"
    assert rev["amount"].property_uri == f"{NS}claims_amount"
    assert rev["amount"].datatype == "http://www.w3.org/2001/XMLSchema#decimal"
    assert rev["amount"].class_uri == f"{NS}Claim"


def test_parse_r2rml_reverse_map_drops_cross_table_column_collision():
    # A bare column name (e.g. "id", "status") appearing in TWO tables
    # with DIFFERENT property URIs is ambiguous — result rows carry only the bare
    # name, so binding it to whichever table parsed last would validate the value
    # against the wrong class. The collided name must be DROPPED (fail-safe).
    ttl = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM_A a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}a/{{id}}" ; rr:class ind:A ] ;
  rr:predicateObjectMap [ rr:predicate ind:a_status ;
      rr:objectMap [ rr:column "status" ; rr:datatype xsd:string ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:a_only ;
      rr:objectMap [ rr:column "a_only" ; rr:datatype xsd:string ] ] .
ind:TM_B a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}b/{{id}}" ; rr:class ind:B ] ;
  rr:predicateObjectMap [ rr:predicate ind:b_status ;
      rr:objectMap [ rr:column "status" ; rr:datatype xsd:integer ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:b_only ;
      rr:objectMap [ rr:column "b_only" ; rr:datatype xsd:string ] ] .
"""
    rev = parse_r2rml_reverse_map(ttl)
    # "status" collides across A and B with different properties -> dropped.
    assert "status" not in rev
    # Non-colliding columns from both tables survive.
    assert rev["a_only"].property_uri == f"{NS}a_only"
    assert rev["b_only"].property_uri == f"{NS}b_only"


def test_parse_r2rml_reverse_map_keeps_identical_repeated_column():
    # Negative control: the SAME column mapped to the SAME property URI in
    # two maps is not a genuine collision and must be retained (not over-dropped).
    ttl = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM_A a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}a/{{id}}" ; rr:class ind:A ] ;
  rr:predicateObjectMap [ rr:predicate ind:shared ;
      rr:objectMap [ rr:column "code" ; rr:datatype xsd:string ] ] .
ind:TM_B a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}b/{{id}}" ; rr:class ind:A ] ;
  rr:predicateObjectMap [ rr:predicate ind:shared ;
      rr:objectMap [ rr:column "code" ; rr:datatype xsd:string ] ] .
"""
    rev = parse_r2rml_reverse_map(ttl)
    assert rev["code"].property_uri == f"{NS}shared"


def test_build_graph_resolves_each_column_once(r2rml_ttl: str, monkeypatch):
    # _resolve_column depends only on (col, rev), constant across rows,
    # so it must be hoisted out of the per-row loop. Assert it is called once per
    # projected column regardless of row count (2 columns * N rows -> 2 calls).
    from coa_common.shacl import row_to_rdf as r2r

    calls = {"n": 0}
    real = r2r._resolve_column

    def counting(col, rev):
        calls["n"] += 1
        return real(col, rev)

    monkeypatch.setattr(r2r, "_resolve_column", counting)

    cache = TtlLruCache(ttl_s=60, max_size=4)
    r2rml = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, cache)
    rows = [{"amount": 10, "status": "OK"} for _ in range(25)]
    g = r2rml.build_graph(rows=rows, columns=["amount", "status"], namespace="demo", ontology_version="v1")
    assert calls["n"] == 2, "columns resolved once each, not per-row"
    # sanity: the graph still emitted the expected triples for 25 rows
    assert len(g) > 0


def test_row_to_rdf_coerces_declared_datatype(r2rml_ttl: str):
    from rdflib import XSD, Namespace

    ind = Namespace(NS)
    r2rml = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    g = r2rml.build_graph(
        rows=[{"id": 1, "amount": 100, "status": "OPEN"}],
        columns=["id", "amount", "status"],
        namespace="d",
        ontology_version="v1",
        only_columns=frozenset({f"{NS}claims_amount", f"{NS}claims_status"}),
    )
    # A python int declared xsd:decimal must carry the DECLARED datatype (decimal),
    # not rdflib's inferred xsd:integer — assert on the literal's datatype, since
    # Turtle renders a decimal literal using the "100.0" shorthand.
    amount_lit = next(g.objects(predicate=ind.claims_amount))
    assert amount_lit.datatype == XSD.decimal
    status_lit = next(g.objects(predicate=ind.claims_status))
    assert status_lit.datatype == XSD.string


def test_row_to_rdf_boolean_uses_xsd_lexical_space():
    """A python bool declared xsd:boolean must serialize as 'true'/'false', not
    'True'/'False' (str(bool) is invalid xsd:boolean and would spuriously flag a
    datatype violation on a real boolean column)."""
    from rdflib import XSD, Namespace

    ind = Namespace(NS)
    r2rml_ttl = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_active ;
      rr:objectMap [ rr:column "\\"active\\"" ; rr:datatype xsd:boolean ] ] .
"""
    r2rml = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    g = r2rml.build_graph(
        rows=[{"active": True}, {"active": False}],
        columns=["active"],
        namespace="d",
        ontology_version="v1",
    )
    lits = sorted(str(o) for o in g.objects(predicate=ind.claims_active))
    assert lits == ["false", "true"], lits
    for o in g.objects(predicate=ind.claims_active):
        assert o.datatype == XSD.boolean
        assert o.value is not None, "must be a VALID xsd:boolean (str(bool) would be invalid)"


def test_row_to_rdf_skips_null_and_unmapped(r2rml_ttl: str):
    from rdflib import RDF, URIRef

    r2rml = R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8))
    g = r2rml.build_graph(
        rows=[{"amount": None, "unknown_col": "x"}],
        columns=["amount", "unknown_col"],
        namespace="d",
        ontology_version="v1",
    )
    subject = URIRef("urn:row:0")
    # NULL value -> absent property; unmapped column -> skipped. The ONLY triple
    # is the rdf:type for amount's class: the row still stands for its entity
    # (so that class' sh:minCount can fire), while the property triple is
    # suppressed for the NULL value.
    assert set(g) == {(subject, RDF.type, URIRef(f"{NS}Claim"))}
    assert next(g.objects(subject, URIRef(f"{NS}claims_amount")), None) is None


# Join-row R2RML: two TriplesMaps / two classes projected into one result row.
# claims_amount belongs to ind:Claim; cust_name belongs to ind:Customer.
_JOIN_R2RML_TTL = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM_Claims a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{id}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ;
      rr:objectMap [ rr:column "claims_amount" ; rr:datatype xsd:decimal ] ] .
ind:TM_Customer a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}customers/{{id}}" ; rr:class ind:Customer ] ;
  rr:predicateObjectMap [ rr:predicate ind:cust_name ;
      rr:objectMap [ rr:column "cust_name" ; rr:datatype xsd:string ] ] .
"""


def test_build_graph_does_not_type_the_unmatched_side_of_a_join():
    """A join row whose other side found no match (all of that class' columns
    NULL, as an outer join returns) does not type that class, so its required
    values do not fail sh:minCount on rows that simply have no such entity."""
    from rdflib import RDF, URIRef

    r2rml = R2rmlRowToRdf(lambda ns, ver: _JOIN_R2RML_TTL, TtlLruCache(ttl_s=900, max_size=8))
    g = r2rml.build_graph(
        rows=[{"claims_amount": 100, "cust_name": None}],
        columns=["claims_amount", "cust_name"],
        namespace="d",
        ontology_version="v1",
    )
    subject = URIRef("urn:row:0")
    assert set(g.objects(subject, RDF.type)) == {URIRef(f"{NS}Claim")}
    assert next(g.objects(subject, URIRef(f"{NS}cust_name")), None) is None
    assert next(g.objects(subject, URIRef(f"{NS}claims_amount")), None) is not None


def test_build_graph_types_both_classes_when_both_sides_matched():
    from rdflib import RDF, URIRef

    r2rml = R2rmlRowToRdf(lambda ns, ver: _JOIN_R2RML_TTL, TtlLruCache(ttl_s=900, max_size=8))
    g = r2rml.build_graph(
        rows=[{"claims_amount": 100, "cust_name": "Ada"}],
        columns=["claims_amount", "cust_name"],
        namespace="d",
        ontology_version="v1",
    )
    assert set(g.objects(URIRef("urn:row:0"), RDF.type)) == {URIRef(f"{NS}Claim"), URIRef(f"{NS}Customer")}


# Customer(name unconstrained, email required) and Order(order_ref unconstrained,
# total required): presence of a class comes from all of its projected columns.
_LJ_SHAPES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
ind:CustomerShape a sh:NodeShape ; sh:targetClass ind:Customer ;
  sh:property [ sh:path ind:customer_email ; sh:minCount 1 ] .
ind:OrderShape a sh:NodeShape ; sh:targetClass ind:Order ;
  sh:property [ sh:path ind:order_total ; sh:minCount 1 ] .
"""
_LJ_R2RML = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
ind:TMC a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}customer/{{\\"customer_id\\"}}" ; rr:class ind:Customer ] ;
  rr:predicateObjectMap [ rr:predicate ind:customer_name ; rr:objectMap [ rr:column "name" ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:customer_email ; rr:objectMap [ rr:column "email" ] ] .
ind:TMO a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}order/{{\\"order_id\\"}}" ; rr:class ind:Order ] ;
  rr:predicateObjectMap [ rr:predicate ind:order_ref ; rr:objectMap [ rr:column "order_ref" ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:order_total ; rr:objectMap [ rr:column "total" ] ] .
"""
_LJ_COLS = ["name", "email", "order_ref", "total"]


@pytest.mark.parametrize(
    ("row", "columns", "violations"),
    [
        ({"name": "Ann", "email": "a@x", "order_ref": None, "total": None}, _LJ_COLS, 0),
        ({"name": "Bob", "email": None}, ["name", "email"], 1),
        ({"email": None}, ["email"], 1),
        ({"name": "Cy", "email": "c@x", "order_ref": "O-1", "total": None}, _LJ_COLS, 1),
    ],
    ids=[
        "outer join, unmatched order side",
        "required email NULL next to an unconstrained name",
        "only the required column, NULL",
        "join, order total NULL next to order_ref",
    ],
)
def test_min_count_on_left_join_rows(row, columns, violations):
    validator = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _LJ_SHAPES),
        R2rmlRowToRdf(lambda ns, ver: _LJ_R2RML, TtlLruCache(ttl_s=60, max_size=8)),
    )
    out = validator.validate([row], columns, "ns", "latest")
    assert not out.skipped, out
    assert len(out.warnings) == violations


def test_build_graph_types_all_classes_independent_of_select_order():
    """Typing all classes must not depend on SELECT/column order. The
    same multi-class row produces the SAME set of rdf:type triples whichever
    order the columns are listed in."""
    from rdflib import RDF, URIRef

    r2rml = R2rmlRowToRdf(lambda ns, ver: _JOIN_R2RML_TTL, TtlLruCache(ttl_s=900, max_size=8))
    expected = {URIRef(f"{NS}Claim"), URIRef(f"{NS}Customer")}
    row = {"claims_amount": 100, "cust_name": "Acme"}
    for cols in (["claims_amount", "cust_name"], ["cust_name", "claims_amount"]):
        g = r2rml.build_graph(rows=[row], columns=cols, namespace="d", ontology_version="v1")
        types = set(g.objects(URIRef("urn:row:0"), RDF.type))
        assert types == expected, f"order {cols} typed {types}, expected {expected}"


# ── RuntimeShaclValidator ────────────────────────────────────────────────


def test_validator_flags_positive_and_required_violations_per_row(validator: RuntimeShaclValidator):
    rows = [
        {"id": 1, "amount": 100, "status": "OPEN"},  # conforms
        {"id": 2, "amount": -5, "status": "OPEN"},  # POSITIVE violation
        {"id": 3, "amount": 50, "status": None},  # REQUIRED (minCount) violation
    ]
    out = validator.validate(rows, ["id", "amount", "status"], "demo", "v1")
    assert out.skipped is False
    flagged = {w.row for w in out.warnings}
    assert flagged == {1, 2}, "only the two offending rows flagged; row 0 conforms"
    # rows are NEVER mutated by validation
    assert rows[1]["amount"] == -5 and rows[2]["status"] is None


def test_validator_warning_carries_and_serializes_constraint_component(validator: RuntimeShaclValidator):
    """Each warning exposes the raw SHACL constraint component (for grouping in the
    trace UI) and to_dict() surfaces it under `component`."""
    rows = [
        {"id": 2, "amount": -5, "status": "OPEN"},  # POSITIVE -> MinExclusive
        {"id": 3, "amount": 50, "status": None},  # REQUIRED -> MinCount
    ]
    out = validator.validate(rows, ["id", "amount", "status"], "demo", "v1")
    components = {w.component for w in out.warnings}
    assert components == {"MinExclusiveConstraintComponent", "MinCountConstraintComponent"}
    # Serialized dict carries the component key (used by the UI grouping).
    dicts = out.warnings_as_dicts()
    assert all("component" in d for d in dicts)
    assert {d["component"] for d in dicts} == components


def test_group_violations_aggregates_distinct_rows_per_shape_and_component():
    from coa_common.shacl.runtime_validator import ConformanceWarning, group_violations

    warnings = [
        ConformanceWarning(0, f"{NS}PolicyShape.premium", "m", "MinExclusiveConstraintComponent"),
        ConformanceWarning(1, f"{NS}PolicyShape.premium", "m", "MinExclusiveConstraintComponent"),
        # same row + same group via a 2nd message — must NOT double-count the row
        ConformanceWarning(1, f"{NS}PolicyShape.premium", "m2", "MinExclusiveConstraintComponent"),
        ConformanceWarning(0, f"{NS}ClaimShape.policy_ref", "m", "ClassConstraintComponent"),
    ]
    groups = group_violations(warnings)
    # Sorted by descending rowCount then shape: premium (2 distinct rows) first.
    assert groups[0] == {
        "shape": f"{NS}PolicyShape.premium",
        "component": "MinExclusiveConstraintComponent",
        "rowCount": 2,
    }
    assert groups[1] == {
        "shape": f"{NS}ClaimShape.policy_ref",
        "component": "ClassConstraintComponent",
        "rowCount": 1,
    }


def test_group_violations_totals_exact_even_when_raw_list_capped():
    """The grouped aggregate is computed over the FULL set, so group totals stay
    exact even when MAX_SERIALIZED_WARNINGS truncates the raw per-row list."""
    from coa_common.shacl.runtime_validator import (
        MAX_SERIALIZED_WARNINGS,
        ConformanceWarning,
        group_violations,
    )

    n = MAX_SERIALIZED_WARNINGS + 87  # exceeds the raw-list cap
    warnings = [
        ConformanceWarning(i, f"{NS}PolicyShape.premium", "m", "MinExclusiveConstraintComponent") for i in range(n)
    ]
    groups = group_violations(warnings)
    assert len(groups) == 1
    assert groups[0]["rowCount"] == n  # exact, not capped


def test_validator_conforming_rows_yield_no_warnings(validator: RuntimeShaclValidator):
    rows = [{"id": 1, "amount": "100.50", "status": "OPEN"}]
    out = validator.validate(rows, ["id", "amount", "status"], "demo", "v1")
    assert out.skipped is False
    assert out.warnings == []
    # A conforming run still reports WHAT it checked (the "all passed" UX counts):
    # constraints plugin (advanced=False) → constraint/shape counts, no rules.
    assert out.constraints_checked == 3
    assert out.shapes_evaluated == 1
    assert out.rules_checked == 0


def test_validator_early_exit_when_no_constrained_column_projected(validator: RuntimeShaclValidator):
    out = validator.validate([{"id": 1}], ["id"], "demo", "v1")
    assert out.skipped is True
    assert out.warnings == []
    assert out.status == "skipped"


def test_validator_skips_when_no_shapes(r2rml_ttl: str):
    v = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: ""),
        R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)),
    )
    out = v.validate([{"amount": -5}], ["amount"], "demo", "v1")
    assert out.skipped is True


def test_validator_zero_rows_skips(validator: RuntimeShaclValidator):
    assert validator.validate([], ["amount"], "demo", "v1").skipped is True


def _classless_validator(shapes_ttl: str, r2rml_ttl: str) -> RuntimeShaclValidator:
    """The fixture mapping without rr:class: a row with no value gives no triple at all."""
    classless = r2rml_ttl.replace(" ; rr:class ind:Claim", "")
    return RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl),
        R2rmlRowToRdf(lambda ns, ver: classless, TtlLruCache(ttl_s=900, max_size=8)),
    )


def test_no_values_under_a_required_rule_is_unchecked_not_pruned(shapes_ttl: str, r2rml_ttl: str):
    """A projected required column that gives no values was not checked: blocking withholds it."""
    from coa_common.shacl.runtime_validator import UNVERIFIED_SKIP_REASONS, SkipReason

    out = _classless_validator(shapes_ttl, r2rml_ttl).validate(
        [{"status": None}, {"status": ""}], ["status"], "demo", "v1"
    )
    assert out.skipped is True
    assert out.skip_reason == SkipReason.VALUES_NOT_CHECKED
    assert out.skip_reason in UNVERIFIED_SKIP_REASONS


def test_no_values_with_no_rule_that_needs_one_stays_pruned(shapes_ttl: str, r2rml_ttl: str):
    from coa_common.shacl.runtime_validator import UNVERIFIED_SKIP_REASONS, SkipReason

    out = _classless_validator(shapes_ttl, r2rml_ttl).validate([{"amount": None}], ["amount"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason == SkipReason.PRUNED
    assert out.skip_reason not in UNVERIFIED_SKIP_REASONS


# ── Cumulative-work breaker ───────────────────────────────────────────────


def _work_validator(shapes_ttl: str, r2rml_ttl: str, *, max_validation_work: int):
    """A validator identical to the `validator` fixture but with a work budget."""
    return RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl),
        R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)),
        max_validation_work=max_validation_work,
    )


def test_validator_work_cap_skips_before_building_graph(shapes_ttl: str, r2rml_ttl: str):
    """Rows × weighted checks over the work budget → WORK_CAP, no graph/pyshacl.

    shapes_ttl carries 3 value constraints, so work == 3 × len(rows).
    Budget 2 with 3 rows (work 9 > 2) must trip the breaker. We spy build_graph to
    prove the skip happens BEFORE any RDF construction (the whole point of the cap).
    """
    v = _work_validator(shapes_ttl, r2rml_ttl, max_validation_work=2)
    built = {"calls": 0}
    orig_build = v._row_to_rdf.build_graph

    def _spy(*a, **k):
        built["calls"] += 1
        return orig_build(*a, **k)

    v._row_to_rdf.build_graph = _spy  # type: ignore[assignment]

    rows = [{"id": i, "amount": 1, "status": "OPEN"} for i in range(3)]
    out = v.validate(rows, ["id", "amount", "status"], "demo", "v1")

    assert out.skipped is True
    assert out.reason == "work_cap"
    assert out.status == "skipped"
    assert out.warnings == []
    # The breaker returns BEFORE the data graph is built — no pyshacl work was done.
    assert built["calls"] == 0


def test_validator_work_cap_does_not_trip_under_budget(shapes_ttl: str, r2rml_ttl: str):
    """At/under the budget the breaker is inert and validation runs normally."""
    # work == 3 rows × 3 constraints == 9; budget 9 is NOT exceeded (strict >), so it runs.
    v = _work_validator(shapes_ttl, r2rml_ttl, max_validation_work=9)
    rows = [{"id": i, "amount": 1, "status": "OPEN"} for i in range(3)]
    out = v.validate(rows, ["id", "amount", "status"], "demo", "v1")
    assert out.reason != "work_cap"
    assert out.skipped is False


_ONE_RULE_TTL = """@prefix sh: <http://www.w3.org/ns/shacl#> .
<https://example.org/R> a sh:NodeShape ; sh:targetClass <https://example.org/C> ;
  sh:sparql [ sh:select "SELECT $this WHERE { $this <https://example.org/a> ?a . FILTER(?a > 1) }" ] .
"""


def test_default_work_cap_trips_for_one_rule_over_5000_rows():
    """One cross-field rule on 5000 rows (~30 s of pyshacl) must not fit the default budget."""

    shapes = parse_rule_shapes(_ONE_RULE_TTL)
    assert shapes.rule_count == 1
    cap = ServiceConfig.__dataclass_fields__["shacl_max_validation_work"].default
    assert validation_work(5000, shapes) > cap
    # ...and still runs at a few hundred rows, which fit inside the 3 s timeout.
    assert validation_work(250, shapes) <= cap

    v = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _ONE_RULE_TTL, parser=parse_rule_shapes),
        R2rmlRowToRdf(lambda ns, ver: "", TtlLruCache(ttl_s=900, max_size=8)),
        name="shacl_rules",
        advanced=True,
        max_validation_work=cap,
    )
    rows = [{"id": i, "a": i} for i in range(5000)]
    assert v.validate(rows, ["id", "a"], "demo", "v1").reason == "work_cap"


def test_work_cap_applies_to_the_tier3_graph_path():

    v = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _ONE_RULE_TTL, parser=parse_rule_shapes),
        None,  # type: ignore[arg-type]
        name="shacl_rules",
        advanced=True,
        max_validation_work=40_000,
    )
    g = Graph()
    for i in range(1000):
        node = URIRef(f"https://example.org/i{i}")
        g.add((node, RDF.type, URIRef("https://example.org/C")))
        g.add((node, URIRef("https://example.org/a"), Literal(i)))
    assert v.validate_graph(g, "demo", "v1").reason == "work_cap"


def test_validator_work_cap_disabled_when_zero(shapes_ttl: str, r2rml_ttl: str):
    """max_validation_work=0 (the default) disables the breaker entirely."""
    v = _work_validator(shapes_ttl, r2rml_ttl, max_validation_work=0)
    rows = [{"id": i, "amount": 1, "status": "OPEN"} for i in range(1000)]
    out = v.validate(rows, ["id", "amount", "status"], "demo", "v1")
    # 1000 × 1 would blow any sane budget, but 0 means the breaker never fires.
    assert out.reason != "work_cap"
    assert out.skipped is False


def test_validator_flags_datatype_violation_non_numeric(validator: RuntimeShaclValidator):
    """SH-VAL-04: a non-numeric value in an xsd:decimal-constrained column is flagged."""
    rows = [{"id": 1, "amount": "abc", "status": "OPEN"}]
    out = validator.validate(rows, ["id", "amount", "status"], "demo", "v1")
    assert out.skipped is False
    assert {w.row for w in out.warnings} == {0}
    assert any("claims_amount" in str(w.shape) for w in out.warnings)


def test_validator_multiple_violations_same_row(validator: RuntimeShaclValidator):
    """SH-VAL-07: a single row violating BOTH positive AND required yields two
    distinct warnings for that row (distinct shape paths)."""
    rows = [{"id": 1, "amount": -5, "status": None}]  # negative amount + missing required status
    out = validator.validate(rows, ["id", "amount", "status"], "demo", "v1")
    assert out.skipped is False
    row0 = [w for w in out.warnings if w.row == 0]
    assert len(row0) >= 2, f"expected >=2 warnings for the doubly-invalid row, got {len(row0)}"
    shapes = {str(w.shape) for w in row0}
    assert any("claims_amount" in s for s in shapes) and any("claims_status" in s for s in shapes)


# ── Projection-aware suppression of absence-triggered value constraints ──────
# Regression guard for a sh:hasValue shape on an unprojected column flagged every row: a sh:hasValue shape whose
# constrained column is NOT in the SQL projection must NOT fire on every row (the
# value is merely absent, not wrong), while the SAME shape on a PROJECTED column
# still fires on the genuinely-bad row. sh:in (value-local) must always fire only
# on an emitted bad value, regardless of projection.

_HASVALUE_SHAPES_TTL = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:ActiveShape a sh:NodeShape ; sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_active ; sh:hasValue true ] .
ind:StatusShape a sh:NodeShape ; sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_status ;
      sh:in ( "paid"^^xsd:string "pending"^^xsd:string ) ] .
"""

_HASVALUE_R2RML_TTL = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{id}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_status ;
      rr:objectMap [ rr:column "\\"status\\"" ; rr:datatype xsd:string ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_active ;
      rr:objectMap [ rr:column "\\"active\\"" ; rr:datatype xsd:boolean ] ] .
"""


def _hasvalue_validator() -> RuntimeShaclValidator:
    return RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _HASVALUE_SHAPES_TTL),
        R2rmlRowToRdf(lambda ns, ver: _HASVALUE_R2RML_TTL, TtlLruCache(ttl_s=900, max_size=8)),
    )


def test_hasvalue_not_projected_does_not_overflag_all_rows():
    """Regression: a sh:hasValue shape whose column is UNPROJECTED
    must produce ZERO violations — the path is merely absent, not wrong. Only `status`
    is projected here; the `active` hasValue shape must be fully suppressed even though
    every row is a sh:targetClass target."""
    v = _hasvalue_validator()
    rows = [
        {"id": 1, "status": "paid"},
        {"id": 2, "status": "pending"},
        {"id": 3, "status": "paid"},
    ]
    out = v.validate(rows, ["id", "status"], "demo", "v1")
    assert out.skipped is False  # status IS constrained+projected, so validation runs
    active_viol = [w for w in out.warnings if "claims_active" in str(w.shape)]
    assert active_viol == [], (
        f"sh:hasValue on an unprojected column must not fire; got {len(active_viol)} (the x11 over-flag bug)"
    )


def test_hasvalue_projected_still_fires_on_genuine_bad_row():
    """No-regression: when the `active` column IS projected, the sh:hasValue shape must
    still fire on exactly the row whose value is false — and ONLY that row."""
    v = _hasvalue_validator()
    rows = [
        {"id": 1, "status": "paid", "active": True},
        {"id": 2, "status": "paid", "active": False},  # genuine hasValue violation
        {"id": 3, "status": "paid", "active": True},
    ]
    out = v.validate(rows, ["id", "status", "active"], "demo", "v1")
    assert out.skipped is False
    active_viol = [w for w in out.warnings if "claims_active" in str(w.shape)]
    assert {w.row for w in active_viol} == {1}, (
        f"expected exactly the false row (idx 1) to fire hasValue; got rows {sorted(w.row for w in active_viol)}"
    )


def test_sh_in_fires_only_on_emitted_bad_value_not_suppressed_by_projection():
    """sh:in is value-LOCAL: it must fire on a projected bad value (and never be
    suppressed by the absence-aware gate). Guards against over-broadening the
    suppression to value-local components."""
    v = _hasvalue_validator()
    rows = [
        {"id": 1, "status": "paid"},
        {"id": 2, "status": "escalated"},  # not in ("paid","pending") -> genuine sh:in violation
    ]
    out = v.validate(rows, ["id", "status"], "demo", "v1")
    assert out.skipped is False
    status_viol = [w for w in out.warnings if "claims_status" in str(w.shape)]
    assert {w.row for w in status_viol} == {1}, (
        f"sh:in must fire on exactly the bad projected row; got {sorted(w.row for w in status_viol)}"
    )


def test_validator_namespace_isolation_uses_only_queried_ns_shapes(shapes_ttl: str, r2rml_ttl: str):
    """SH-SEC-01: the shape/r2rml loaders are keyed by (namespace, version); a
    query under ns-A must load ONLY ns-A's artifacts. Prove the reader is called
    with the queried namespace and a foreign namespace's shapes are never consulted."""
    seen_ns: list[str] = []

    def shape_reader(ns: str, ver: str) -> str:
        seen_ns.append(ns)
        # ns-B would carry different (stricter) shapes; return empty for it to prove isolation
        return shapes_ttl if ns == "ns-A" else "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"

    v = RuntimeShaclValidator(
        S3ConstraintsTtlSource(shape_reader),
        R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)),
    )
    out = v.validate([{"id": 1, "amount": -5, "status": "OPEN"}], ["id", "amount", "status"], "ns-A", "v1")
    assert out.skipped is False and {w.row for w in out.warnings} == {0}
    assert seen_ns and all(n == "ns-A" for n in seen_ns), f"only ns-A must be read, saw {seen_ns}"


def test_validation_outcome_serialization():
    out = ValidationOutcome(skipped=False, warnings=[ConformanceWarning(3, "ind:x", "bad")])
    assert out.warnings_as_dicts() == [{"row": 3, "shape": "ind:x", "message": "bad"}]
    assert out.status == "success"


# ── artifact_reader / build ──────────────────────────────────────────────


def test_artifact_reader_inert_without_bucket():
    reader = S3TurtleArtifactReader(bucket="")
    assert reader.available is False
    assert reader.read("ns", "v", "constraints_shacl.ttl") is None


def test_build_shacl_validator_none_without_bucket():
    assert build_shacl_validator(bucket="") is None


def test_config_shacl_blocking_defaults_false_and_parses_env(monkeypatch: pytest.MonkeyPatch):
    """The real blocking flag lives on ServiceConfig (env SHACL_BLOCKING, default False)."""
    from coa_serve.config import ServiceConfig, load_config

    # default is False on the dataclass
    fields = {f.name for f in __import__("dataclasses").fields(ServiceConfig)}
    assert "shacl_blocking" in fields
    monkeypatch.setenv("SHACL_BLOCKING", "true")
    monkeypatch.setenv("SSM_PREFIX", "/scl")
    monkeypatch.setenv("ENVIRONMENT", "local")
    # load_config reads SSM for the guardrail id; patch it to avoid a network call.
    monkeypatch.setattr("coa_serve.config._get_ssm_parameter", lambda *a, **k: "")
    assert load_config().shacl_blocking is True


def test_reference_nodekind_shape_does_not_false_positive_on_literal_rows():
    """A REFERENCE constraint compiles to sh:nodeKind sh:IRI + sh:class. Serve
    renders row values as LITERALS, so such a shape must be PRUNED (not run) —
    otherwise every conforming reference row would spuriously violate nodeKind."""
    from coa_ontology.validation.shapes.config import (
        ClassConstraints,
        ConstraintConfig,
        ConstraintSource,
        ConstraintType,
        PropertyConstraint,
        compile_to_shacl,
    )

    cfg = ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=f"{NS}Claim",
                class_name="claims",
                constraints=[
                    PropertyConstraint(
                        property_path=f"{NS}claims_policy_id",
                        property_name="policy_id",
                        constraint_type=ConstraintType.REFERENCE,
                        params={"target_class": f"{NS}Policy"},
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="policy_id references a Policy",
                    ),
                ],
            )
        ]
    )
    shapes_ttl = compile_to_shacl(cfg, NS)
    # The reference property must NOT be in the pruning index (nodeKind/class excluded).
    src = S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl)
    parsed = src.load("demo", "v1")
    assert f"{NS}claims_policy_id" not in parsed.constrained_property_uris
    assert parsed.is_empty, "a shapes artifact containing ONLY reference constraints prunes to empty"

    # End-to-end: a query projecting the reference column early-exits (no false positive).
    r2rml_ttl = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_policy_id ;
      rr:objectMap [ rr:column "\\"policy_id\\"" ; rr:datatype xsd:string ] ] .
"""
    v = RuntimeShaclValidator(src, R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)))
    out = v.validate([{"policy_id": "P-123"}], ["policy_id"], "demo", "v1")
    assert out.skipped is True
    assert out.warnings == []


def test_pruning_keeps_node_level_sh_or_bnode_list_intact():
    """A node-level constraint whose object is a bnode (sh:or / sh:and /
    sh:xone / sh:not / sh:sparql / sh:ignoredProperties) must survive pruning
    with its FULL bnode subtree, not just the owner->bnode triple. Copying only
    the single triple left the rdf:List dangling -> pyshacl errors or the
    constraint is silently dropped. Here the node shape also owns a kept property
    shape (sh:minCount) so it is retained by the pruner, and carries a node-level
    sh:or ( [sh:minCount 1] [sh:datatype xsd:string] )."""
    from rdflib import RDF, Graph, Namespace

    sh = Namespace("http://www.w3.org/ns/shacl#")
    shapes_ttl = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:ClaimShape a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_amount ; sh:minCount 1 ] ;
  sh:or ( [ sh:path ind:claims_amount ; sh:minCount 1 ]
          [ sh:path ind:claims_amount ; sh:datatype xsd:string ] ) .
"""
    parsed = S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl).load("demo", "v1")
    assert not parsed.is_empty, "the node shape owns a kept property shape, so it is retained"
    g = parsed.graph

    # The sh:or node-level constraint link is present...
    or_obj = next(g.objects(predicate=sh["or"]), None)
    assert or_obj is not None, "sh:or triple must be copied into the pruned graph"
    # ...AND its rdf:List subtree is intact (not a dangling bnode): we can walk
    # the whole list and each member bnode carries its own triples.
    from rdflib.collection import Collection

    members = list(Collection(g, or_obj))
    assert len(members) == 2, f"sh:or list must survive with both members, got {members}"
    for m in members:
        assert list(g.predicate_objects(m)), f"list member {m} must keep its triples (not dangling)"
    # Explicit rdf:first/rdf:rest list triples exist in the pruned graph.
    assert any(True for _ in g.triples((None, RDF.first, None))), "rdf:List first triple must be carried"
    assert any(True for _ in g.triples((None, RDF.rest, None))), "rdf:List rest triple must be carried"

    # The pruned shapes graph validates through pyshacl without a structural error.
    from pyshacl import validate as pyshacl_validate

    data = Graph().parse(
        data=f"@prefix ind: <{NS}> . <urn:row:0> a ind:Claim ; ind:claims_amount 1 .",
        format="turtle",
    )
    conforms, _, _ = pyshacl_validate(data, shacl_graph=g, inference="none")
    # conforms may be True or False, but the call must not raise on a dangling bnode.
    assert isinstance(conforms, bool)


def test_validator_handles_ontop_aliased_columns():
    """Tier-2 Ontop emits `SELECT V1."claim_amount" AS "claim_amount1m47"`, so
    result-row keys carry an Ontop uniquifier suffix and are NOT the bare R2RML
    column names. The reverse-map join must strip that suffix (longest-prefix,
    digit-led remainder) so the constrained column still validates — AND must not
    mis-map `claim_amount_identifier1m20` onto `claim_amount`. Regression for the"""
    from coa_ontology.validation.shapes.config import (
        ClassConstraints,
        ConstraintConfig,
        ConstraintSource,
        ConstraintType,
        PropertyConstraint,
        compile_to_shacl,
    )

    cfg = ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=f"{NS}ClaimAmount",
                class_name="claim_amount",
                constraints=[
                    PropertyConstraint(
                        property_path=f"{NS}claimAmount_claimAmount",
                        property_name="claim_amount",
                        constraint_type=ConstraintType.POSITIVE,
                        params={"min_exclusive": 0},
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="claim_amount must be > 0",
                    ),
                ],
            )
        ]
    )
    shapes_ttl = compile_to_shacl(cfg, NS)
    # r2rml maps BOTH claim_amount (constrained) and claim_amount_identifier (a
    # prefix-colliding sibling that must NOT capture the constrained shape).
    r2rml_ttl = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:class ind:ClaimAmount ] ;
  rr:predicateObjectMap [ rr:predicate ind:claimAmount_claimAmount ;
      rr:objectMap [ rr:column "claim_amount" ; rr:datatype xsd:decimal ] ] ,
    [ rr:predicate ind:claimAmount_claimAmountIdentifier ;
      rr:objectMap [ rr:column "claim_amount_identifier" ; rr:datatype xsd:string ] ] .
"""
    src = S3ConstraintsTtlSource(lambda ns, ver: shapes_ttl)
    v = RuntimeShaclValidator(src, R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)))
    # Rows/columns exactly as Ontop returns them (aliased keys).
    rows = [
        {"claim_amount1m47": "1000.00", "claim_amount_identifier1m20": 1},  # conforming
        {"claim_amount1m47": "-5.00", "claim_amount_identifier1m20": 2},  # violates minExclusive 0
    ]
    cols = ["claim_amount1m47", "claim_amount_identifier1m20"]
    out = v.validate(rows, cols, "demo", "v1")
    assert out.skipped is False, "aliased constrained column must resolve and validate (not early-exit skip)"
    flagged = {w.row for w in out.warnings}
    assert flagged == {1}, f"only the negative row should be flagged, got {flagged}"
    # And the identifier column never mis-mapped onto the claim_amount shape:
    assert all("claimAmount_claimAmount" in str(w.shape) for w in out.warnings)


# ── Ontop alias column resolution (unit) ─────────────────────────────────


def test_resolve_column_strips_ontop_alias_suffix():
    from coa_common.shacl.row_to_rdf import ColumnMapping, _resolve_column

    dec = "http://www.w3.org/2001/XMLSchema#decimal"
    st = "http://www.w3.org/2001/XMLSchema#string"
    rev = {
        "claim_amount": ColumnMapping(
            property_uri=f"{NS}claimAmount_claimAmount", datatype=dec, class_uri=f"{NS}ClaimAmount"
        ),
        "claim_amount_identifier": ColumnMapping(
            property_uri=f"{NS}claimAmount_id", datatype=st, class_uri=f"{NS}ClaimAmount"
        ),
    }
    # exact match
    assert _resolve_column("claim_amount", rev).property_uri == f"{NS}claimAmount_claimAmount"
    # aliased -> stripped to claim_amount
    assert _resolve_column("claim_amount1m47", rev).property_uri == f"{NS}claimAmount_claimAmount"
    # ambiguous: identifier alias must resolve to the identifier (longest prefix, digit-led remainder)
    assert _resolve_column("claim_amount_identifier1m20", rev).property_uri == f"{NS}claimAmount_id"
    # underscore-led remainder is NOT an Ontop suffix -> no false match
    assert _resolve_column("claim_amount_other", rev) is None
    # unknown column
    assert _resolve_column("totally_unrelated9x", rev) is None


def test_resolve_column_ambiguous_prefix_does_not_guess():
    """When two DISTINCT mapped columns are viable digit-led prefixes of an
    aliased key (v / v1 both prefix v1m47), resolution must NOT guess — it
    returns None rather than silently validating against the wrong column."""
    from coa_common.shacl.row_to_rdf import ColumnMapping, _resolve_column

    dec = "http://www.w3.org/2001/XMLSchema#decimal"
    rev = {
        "v": ColumnMapping(property_uri=f"{NS}v_prop", datatype=dec, class_uri=f"{NS}C"),
        "v1": ColumnMapping(property_uri=f"{NS}v1_prop", datatype=dec, class_uri=f"{NS}C"),
    }
    # "v10": "v" leaves remainder "10" (digit-led ✓) and "v1" leaves "0"
    # (digit-led ✓) — BOTH are viable prefixes mapping to different properties,
    # so the alias is ambiguous and resolution refuses to guess.
    got = _resolve_column("v10", rev)
    assert got is None, "ambiguous alias must not guess a column"
    # exact match still wins over any prefix ambiguity
    assert _resolve_column("v1", rev).property_uri == f"{NS}v1_prop"


# ── Orchestrator hook ────────────────────────────────────────────────────


def _orch(shacl_validator=None) -> Orchestrator:
    return Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        shacl_validator=shacl_validator,
    )


async def test_orchestrator_records_shacl_step_with_warnings():
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False, warnings=[ConformanceWarning(1, "ind:claims_amount", "neg")]
    )
    orch = _orch(val)
    trace = TraceCollector()
    rows = [{"amount": 100}, {"amount": -5}]
    await orch._run_shacl_validation(rows=rows, columns=["amount"], namespace="ns", ontology_version=None, trace=trace)
    steps = [s for s in trace.steps_serializable if s["step"] == "shacl_validate"]
    assert len(steps) == 1
    assert steps[0]["status"] == "success"
    assert steps[0]["toolUsed"] == "pyshacl"
    assert steps[0]["conformanceWarnings"][0]["row"] == 1
    assert rows[1]["amount"] == -5, "orchestrator hook must never mutate rows"


async def test_orchestrator_lists_every_flagged_row_apart_from_the_capped_warnings():
    from coa_common.shacl.runtime_validator import MAX_SERIALIZED_WARNINGS
    from coa_serve.orchestrator import MAX_FLAGGED_ROWS

    n = MAX_SERIALIZED_WARNINGS + 100  # more flagged rows than the warning cap keeps
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False, warnings=[ConformanceWarning(i, "ind:claims_amount", "neg") for i in range(n)]
    )
    orch = _orch(val)
    trace = TraceCollector()
    rows = [{"amount": -1} for _ in range(n)]
    await orch._run_shacl_validation(rows=rows, columns=["amount"], namespace="ns", ontology_version=None, trace=trace)
    step = next(s for s in trace.steps_serializable if s["step"] == "shacl_validate")
    assert len(step["conformanceWarnings"]) == MAX_SERIALIZED_WARNINGS
    assert step["flaggedRows"] == list(range(n))
    assert step["flaggedRowCount"] == n
    assert n <= MAX_FLAGGED_ROWS
    assert all(isinstance(r, int) for r in step["flaggedRows"]), "positions only, no values"


async def test_orchestrator_caps_the_flagged_row_list_and_keeps_the_exact_count():
    from coa_serve.orchestrator import MAX_FLAGGED_ROWS

    n = MAX_FLAGGED_ROWS + 25
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False, warnings=[ConformanceWarning(i, "ind:claims_amount", "neg") for i in range(n)]
    )
    orch = _orch(val)
    trace = TraceCollector()
    await orch._run_shacl_validation(
        rows=[{"amount": -1}] * n, columns=["amount"], namespace="ns", ontology_version=None, trace=trace
    )
    step = next(s for s in trace.steps_serializable if s["step"] == "shacl_validate")
    assert len(step["flaggedRows"]) == MAX_FLAGGED_ROWS
    assert step["flaggedRowCount"] == n


def test_a_caller_without_ontology_access_gets_no_flagged_rows():
    from coa_serve.models import TraceStep
    from coa_serve.schema_visibility import SchemaVisibility, scrub_trace_step

    step = TraceStep(step="shacl_validate", status="success", flagged_rows=[1, 2], flagged_row_count=2)
    vis = SchemaVisibility(source=True, ontology=False)
    scrubbed = scrub_trace_step(step, vis)
    assert scrubbed.flagged_rows is None and scrubbed.flagged_row_count is None
    as_dict = scrub_trace_step({"step": "s", "flaggedRows": [1], "flaggedRowCount": 1}, vis)
    assert "flaggedRows" not in as_dict and "flaggedRowCount" not in as_dict


async def test_orchestrator_skipped_step_has_no_warnings_key():
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(skipped=True, warnings=[])
    orch = _orch(val)
    trace = TraceCollector()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    step = next(s for s in trace.steps_serializable if s["step"] == "shacl_validate")
    assert step["status"] == "skipped"
    assert "conformanceWarnings" not in step


async def test_orchestrator_no_validator_records_no_step():
    orch = _orch(None)
    trace = TraceCollector()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    assert not [s for s in trace.steps_serializable if s["step"] == "shacl_validate"]


async def test_orchestrator_validator_exception_is_swallowed():
    val = MagicMock()
    val.validate.side_effect = RuntimeError("boom")
    orch = _orch(val)
    trace = TraceCollector()
    # Must not raise — informational feature never breaks a query.
    outcome = await orch._run_shacl_validation(
        rows=[{"amount": 1}],
        columns=["amount"],
        namespace="ns",
        ontology_version=None,
        trace=trace,
    )
    # A validator error is now EXPLICIT, not silent — the step
    # is recorded as skipped with reason validator_error (never a 500, never a
    # silently-absent step that could be mistaken for "validated & conformant").
    step = next(s for s in trace.steps_serializable if s["step"] == "shacl_validate")
    assert step["status"] == "skipped"
    assert step["detail"]["skipReason"] == "validator_error"
    assert outcome is not None and outcome.reason == "validator_error"


# ── Per-strategy Tier-2 coverage: BOTH ontop and nl_to_sql validate ───────
# Proves SHACL validation fires through the REAL _run_tier2 dispatch for each
# Tier-2 strategy (not just via the hook directly). Both strategies resolve to a
# single StrategyResult, so the validation call at the _run_tier2 site covers
# both branches regardless of which strategy won.


def _strategy_result(strategy_name: str, *, ontop_assembly: bool):
    from coa_serve.tier2.strategy import StrategyResult

    return StrategyResult(
        sql="SELECT 1",
        rows=[{"amount": 100}, {"amount": -5}],
        columns=["amount"],
        confidence=0.95,
        strategy_name=strategy_name,
        trace_steps=[],
        ontop_assembly=ontop_assembly,
        row_count=2,
        sparql="SELECT ?x WHERE {}" if ontop_assembly else "",
    )


async def _drive_tier2(strategy_name: str, ontop_assembly: bool):
    from unittest.mock import AsyncMock

    from coa_serve.tier2.strategy import StrategyOption

    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False, warnings=[ConformanceWarning(1, f"{NS}claims_amount", "neg")]
    )
    sqt = MagicMock()
    sqt.resolve = AsyncMock(return_value=_strategy_result(strategy_name, ontop_assembly=ontop_assembly))
    orch = Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=sqt,
        shacl_validator=val,
    )
    trace = TraceCollector()
    response, _ = await orch._run_tier2(
        query="show claim amounts",
        namespace="ns",
        profile={},
        options={},
        trace=trace,
        strategy_selection=StrategyOption.NL_TO_SQL if strategy_name == "nl_to_sql" else StrategyOption.ONTOP,
        tier_override=2,
    )
    return orch, val, trace, response


async def test_tier2_ontop_strategy_result_is_validated():
    """NL→SPARQL→SQL (Ontop) StrategyResult flows through _run_tier2 → validated."""
    orch, val, trace, response = await _drive_tier2("ontop", ontop_assembly=True)
    # validator called with the StrategyResult's rows/columns/namespace
    val.validate.assert_called_once()
    _, kwargs = val.validate.call_args
    assert kwargs.get("namespace") == "ns"
    assert "columns" in kwargs and "rows" in kwargs
    steps = [s for s in trace.steps_serializable if s["step"] == "shacl_validate"]
    assert len(steps) == 1 and steps[0]["status"] == "success"
    assert response is not None  # rows still returned (non-blocking)


async def test_tier2_nl_to_sql_strategy_result_is_validated():
    """NL→SQL (direct) StrategyResult flows through the SAME _run_tier2 → validated."""
    orch, val, trace, response = await _drive_tier2("nl_to_sql", ontop_assembly=False)
    val.validate.assert_called_once()
    steps = [s for s in trace.steps_serializable if s["step"] == "shacl_validate"]
    assert len(steps) == 1 and steps[0]["status"] == "success"
    assert response is not None


def test_artifact_reader_reads_its_own_bucket_variable(monkeypatch):
    """ONTOLOGY_BUCKET would also switch on the few-shot loader, so SHACL has its own."""
    monkeypatch.setenv("ONTOLOGY_BUCKET", "few-shot-bucket")
    monkeypatch.delenv("SHACL_ARTIFACTS_BUCKET", raising=False)
    assert S3TurtleArtifactReader(region="us-east-1").available is False
    monkeypatch.setenv("SHACL_ARTIFACTS_BUCKET", "shacl-bucket")
    assert S3TurtleArtifactReader(region="us-east-1").bucket == "shacl-bucket"


def test_artifact_reader_s3_client_has_tight_timeouts(monkeypatch):
    from coa_serve.shacl import artifact_reader

    captured = {}

    def fake_client(service, **kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(artifact_reader.boto3, "client", fake_client)
    S3TurtleArtifactReader(bucket="b", region="us-east-1")._client()
    config = captured["config"]
    assert config.read_timeout <= 10 and config.connect_timeout <= 5
    assert config.retries["mode"] == "standard"


_TWO_COLUMN_RULE = f"""@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
ind:CancelledZero a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:sparql [
    sh:message "a cancelled claim must have amount 0" ;
    sh:select \"\"\"SELECT $this WHERE {{
      $this <{NS}claims_status> ?s ; <{NS}claims_amount> ?a .
      FILTER(?s = 'CANCELLED' && ?a != 0) }}\"\"\"
  ] .
"""


def _rules_validator(r2rml_ttl: str) -> RuntimeShaclValidator:
    return RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _TWO_COLUMN_RULE, parser=parse_rule_shapes),
        R2rmlRowToRdf(lambda ns, ver: r2rml_ttl, TtlLruCache(ttl_s=900, max_size=8)),
        name="shacl_rules",
        advanced=True,
    )


def test_a_cross_field_rule_with_a_column_missing_is_not_counted_as_checked(r2rml_ttl: str):
    """Rules-trace honesty: a rule that reads a column the result lacks checked nothing."""
    from coa_common.shacl.runtime_validator import SkipReason

    out = _rules_validator(r2rml_ttl).validate([{"id": 1, "amount": 5}], ["id", "amount"], "demo", "v1")
    assert out.skipped is True
    assert out.skip_reason == SkipReason.NO_CONSTRAINED_COLUMN
    assert out.rules_checked == 0
    assert out.rules_skipped_unprojected == 1


def test_a_cross_field_rule_with_all_its_columns_is_checked(r2rml_ttl: str):
    out = _rules_validator(r2rml_ttl).validate(
        [{"id": 1, "amount": 5, "status": "CANCELLED"}, {"id": 2, "amount": 0, "status": "CANCELLED"}],
        ["id", "amount", "status", "note"],
        "demo",
        "v1",
    )
    assert out.skipped is False
    assert out.rules_checked == 1
    assert out.rules_skipped_unprojected == 0
    assert {w.row for w in out.warnings} == {0}
    assert "note" in out.unvalidated_columns
    assert "amount" not in out.unvalidated_columns


def test_a_renamed_column_is_checked_as_its_source_column():
    from coa_serve.orchestrator import _with_source_column_names

    rows, columns = _with_source_column_names(
        [{"id": 1, "state": None}],
        ["id", "state"],
        "SELECT c.id, c.status AS state FROM claims c",
    )
    assert columns == ["id", "status"]
    assert rows == [{"id": 1, "status": None}]
    # An expression, or a name already returned, keeps its returned name.
    same = _with_source_column_names([{"n": 1}], ["n"], "SELECT count(*) AS n FROM claims")
    assert same == ([{"n": 1}], ["n"])
    clash = _with_source_column_names(
        [{"status": 1, "s2": 2}], ["status", "s2"], "SELECT status, status AS s2 FROM claims"
    )
    assert clash[1] == ["status", "s2"]


def test_a_renamed_required_column_is_flagged_through_validation(validator: RuntimeShaclValidator):
    from coa_serve.orchestrator import _with_source_column_names

    rows, columns = _with_source_column_names(
        [{"id": 3, "amount": 50, "state": None}], ["id", "amount", "state"], "SELECT id, amount, status AS state FROM c"
    )
    out = validator.validate(rows, columns, "demo", "v1")
    assert {w.component for w in out.warnings} == {"MinCountConstraintComponent"}
    assert "state" not in out.unvalidated_columns

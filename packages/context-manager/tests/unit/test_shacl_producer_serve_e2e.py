# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end round-trip: PRODUCER compiles SHACL -> SERVE consumes + validates.

This is the closing test for the feature. It proves the two halves that
live in different packages actually interoperate on the real artifact contract:

  producer  coa_ontology.validation.shapes.config.compile_to_shacl / compile_rules_to_shacl
  serve     coa_serve.shacl  (S3ConstraintsTtlSource + _parse_rules + RuntimeShaclValidator
            constraints/advanced modes)

No mocks of the compile output — the exact turtle the producer would write to
``constraints_shacl.ttl`` / ``rules_shacl.ttl`` is fed straight into the serve
loaders, and a bad row is flagged while a good row passes. If the producer's
emitted shapes and the serve reverse-map/validator ever drift, this breaks.
"""

from __future__ import annotations

import pytest
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.shacl.shape_source import S3ConstraintsTtlSource, _parse_rules

# Producer side
from coa_ontology.validation.shapes.config import (
    ClassConstraints,
    ConstraintConfig,
    ConstraintSource,
    ConstraintType,
    PropertyConstraint,
    compile_rules_to_shacl,
    compile_to_shacl,
)

# Serve side
from coa_serve.shacl import RuntimeShaclValidator

pytestmark = pytest.mark.unit

_P = "http://example.org/ind#"

# R2RML mapping Policy rows: columns status/effective_date/expiration_date ->
# ind: properties, class ind:Policy. Matches the property URIs the compiler emits.
# NOTE: ``build_r2rml`` (inducer/strategies/base.py) emits an ``rr:datatype`` for
# EVERY datatype column, defaulting to xsd:string for text (xsd_for_column never
# returns None). ``status`` therefore carries ``rr:datatype xsd:string`` here to
# match the real artifact contract — RowToRdf._typed_literal then emits the value
# as ``"active"^^xsd:string``, and the compiled sh:in members must be typed to the
# same term (pyshacl sh:in uses strict term equality). An untyped mapping here
# would only agree with plain sh:in members by coincidence and hide that contract.
_R2RML = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{_P}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

<#TM> a rr:TriplesMap ;
  rr:subjectMap [ rr:class ind:Policy ; rr:template "urn:policy:{{status}}" ] ;
  rr:predicateObjectMap [ rr:predicate ind:status ;
     rr:objectMap [ rr:column "status" ; rr:datatype xsd:string ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:effectiveDate ;
     rr:objectMap [ rr:column "effective_date" ; rr:datatype xsd:date ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:expirationDate ;
     rr:objectMap [ rr:column "expiration_date" ; rr:datatype xsd:date ] ] .
"""


def _config():
    return ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=_P + "Policy",
                class_name="Policy",
                constraints=[
                    PropertyConstraint(
                        property_path=_P + "status",
                        property_name="status",
                        constraint_type=ConstraintType.ENUM,
                        params={"allowed_values": ["active", "expired", "cancelled"]},
                        source=ConstraintSource.LLM_INFERRED,
                        description="status must be a known value",
                    ),
                    PropertyConstraint(
                        property_path=_P + "effectiveDate",
                        property_name="effectiveDate",
                        constraint_type=ConstraintType.TEMPORAL,
                        params={"other_property": _P + "expirationDate", "operator": "lessThan"},
                        source=ConstraintSource.LLM_INFERRED,
                        description="effective date must be before expiration date",
                    ),
                ],
            )
        ]
    )


def _row_to_rdf():
    from coa_serve.clients.ttl_cache import TtlLruCache

    cache = TtlLruCache(ttl_s=60.0, max_size=16)
    return R2rmlRowToRdf(lambda n, v: _R2RML, cache)


def test_producer_constraints_flag_bad_enum_value_in_serve():
    """compile_to_shacl(enum) -> sh:in -> serve constraints validator flags a row
    whose status is outside the allowed set, passes a row inside it."""
    constraints_ttl = compile_to_shacl(_config(), _P)
    source = S3ConstraintsTtlSource(lambda n, v: constraints_ttl)  # default constraints parser
    validator = RuntimeShaclValidator(source, _row_to_rdf(), name="shacl_constraints", advanced=False)

    rows = [{"status": "active"}, {"status": "BOGUS"}]
    outcome = validator.validate(rows, ["status"], "ns", "v")

    assert not outcome.skipped, f"unexpected skip: {outcome.skip_reason}"
    flagged_rows = {w.row for w in outcome.warnings}
    assert 1 in flagged_rows  # the BOGUS row
    assert 0 not in flagged_rows  # active is allowed


def test_producer_rules_flag_bad_temporal_order_in_serve():
    """compile_rules_to_shacl(temporal) -> sh:sparql -> serve RULES validator
    (advanced=True) flags a row whose effective_date >= expiration_date."""
    rules_ttl = compile_rules_to_shacl(_config(), _P)
    assert rules_ttl.strip(), "producer should emit a rules artifact for a structured temporal rule"

    source = S3ConstraintsTtlSource(lambda n, v: rules_ttl, parser=_parse_rules)
    validator = RuntimeShaclValidator(source, _row_to_rdf(), name="shacl_rules", advanced=True)

    cols = ["status", "effective_date", "expiration_date"]
    rows = [
        {"status": "active", "effective_date": "2020-01-01", "expiration_date": "2021-01-01"},  # ok
        {"status": "active", "effective_date": "2020-01-01", "expiration_date": "2019-01-01"},  # bad
    ]
    outcome = validator.validate(rows, cols, "ns", "v")

    assert not outcome.skipped, f"unexpected skip: {outcome.skip_reason}"
    flagged_rows = {w.row for w in outcome.warnings}
    assert 1 in flagged_rows  # effective >= expiration
    assert 0 not in flagged_rows  # correct order passes


def test_producer_emits_no_rules_artifact_for_freetext_custom():
    """A free-text custom rule must NOT produce a rules artifact (honest skip)."""
    cfg = ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=_P + "Policy",
                class_name="Policy",
                constraints=[
                    PropertyConstraint(
                        property_path=_P + "note",
                        property_name="note",
                        constraint_type=ConstraintType.CUSTOM,
                        params={},
                        source=ConstraintSource.LLM_INFERRED,
                        description="some free-text business rule",
                    )
                ],
            )
        ]
    )
    assert compile_rules_to_shacl(cfg, _P) == ""


# R2RML with a boolean coverage column + status, for the hasValue golden round-trip.
_R2RML_COVERAGE = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{_P}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

<#TM> a rr:TriplesMap ;
  rr:subjectMap [ rr:class ind:Policy ; rr:template "urn:policy:{{status}}" ] ;
  rr:predicateObjectMap [ rr:predicate ind:status ;
     rr:objectMap [ rr:column "status" ; rr:datatype xsd:string ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:coverageActive ;
     rr:objectMap [ rr:column "coverage_active" ; rr:datatype xsd:boolean ] ] .
"""


def _coverage_config():
    xsd_bool = "http://www.w3.org/2001/XMLSchema#boolean"
    return ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=_P + "Policy",
                class_name="Policy",
                constraints=[
                    PropertyConstraint(
                        property_path=_P + "status",
                        property_name="status",
                        constraint_type=ConstraintType.ENUM,
                        params={"allowed_values": ["active", "expired", "cancelled"]},
                        source=ConstraintSource.LLM_INFERRED,
                        description="status must be a known value",
                    ),
                    PropertyConstraint(
                        property_path=_P + "coverageActive",
                        property_name="coverageActive",
                        constraint_type=ConstraintType.HAS_VALUE,
                        params={"value": True, "datatype": xsd_bool},
                        source=ConstraintSource.LLM_INFERRED,
                        description="coverage must be active",
                    ),
                ],
            )
        ]
    )


def test_producer_hasvalue_golden_roundtrip_projection_aware():
    """Golden round-trip for a sh:hasValue shape on an unprojected column flagged every row. The REAL producer
    compiles sh:in(status) + sh:hasValue(coverageActive=true). Through the serve
    validator:
      * when coverage_active is NOT projected, the hasValue shape must NOT fire on
        any row (absent path != bad data) — only the genuine bad-status row flags;
      * when coverage_active IS projected, hasValue fires on exactly the false row.
    """
    from coa_serve.clients.ttl_cache import TtlLruCache

    constraints_ttl = compile_to_shacl(_coverage_config(), _P)
    source = S3ConstraintsTtlSource(lambda n, v: constraints_ttl)
    row_to_rdf = R2rmlRowToRdf(lambda n, v: _R2RML_COVERAGE, TtlLruCache(ttl_s=60.0, max_size=16))
    validator = RuntimeShaclValidator(source, row_to_rdf, name="shacl_constraints", advanced=False)

    rows = [
        {"status": "active", "coverage_active": True},
        {"status": "active", "coverage_active": False},  # only genuine hasValue violation
        {"status": "BOGUS", "coverage_active": True},  # only genuine sh:in violation
    ]

    # (a) coverage_active UNPROJECTED: hasValue must be fully suppressed; only the
    #     bad-status row (idx 2) flags. This is the x11-over-flag guard.
    out = validator.validate(rows, ["status"], "ns", "v")
    assert not out.skipped, f"unexpected skip: {out.skip_reason}"
    cov = [w for w in out.warnings if "coverageActive" in str(w.shape)]
    assert cov == [], f"hasValue on unprojected column must not fire; got {len(cov)}"
    status_rows = {w.row for w in out.warnings if "status" in str(w.shape)}
    assert status_rows == {2}, f"sh:in should fire only row 2; got {status_rows}"

    # (b) coverage_active PROJECTED: hasValue fires on exactly the false row (idx 1).
    out2 = validator.validate(rows, ["status", "coverage_active"], "ns", "v")
    assert not out2.skipped, f"unexpected skip: {out2.skip_reason}"
    cov2 = {w.row for w in out2.warnings if "coverageActive" in str(w.shape)}
    assert cov2 == {1}, f"hasValue should fire only the false row (idx 1); got {cov2}"

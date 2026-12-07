# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An empty string in a result row stands for "no value", exactly like NULL."""

from __future__ import annotations

import pytest
from coa_common.shacl import RuntimeShaclValidator, S3ConstraintsTtlSource, parse_rule_shapes
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.ttl_cache import TtlLruCache

pytestmark = pytest.mark.unit

NS = "http://ex.org/ont#"

_R2RML = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{\\"id\\"}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:start ; rr:objectMap [ rr:column "start_date" ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:end ; rr:objectMap [ rr:column "end_date" ] ] .
"""

_PFX = f"@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix ind: <{NS}> . "
_CROSS_FIELD = _PFX + (
    'ind:OrderedDates a sh:NodeShape ; sh:targetClass ind:Claim ; sh:sparql [ sh:message "end before start" ; '
    'sh:select """SELECT $this WHERE { $this ind:start ?s . $this ind:end ?e . FILTER(?e < ?s) }""" ] .'
)
_REQUIRED = _PFX + (
    "ind:Req a sh:NodeShape ; sh:targetClass ind:Claim ; sh:property [ sh:path ind:end ; sh:minCount 1 ] ."
)


def _validator(shapes: str, *, rules: bool) -> RuntimeShaclValidator:
    row_to_rdf = R2rmlRowToRdf(lambda ns, ver: _R2RML, TtlLruCache(ttl_s=900, max_size=8))
    if rules:
        return RuntimeShaclValidator(
            S3ConstraintsTtlSource(lambda ns, ver: shapes, parser=parse_rule_shapes),
            row_to_rdf,
            name="shacl_rules",
            advanced=True,
        )
    return RuntimeShaclValidator(S3ConstraintsTtlSource(lambda ns, ver: shapes), row_to_rdf)


_COLS = ["id", "start_date", "end_date"]


def test_empty_string_emits_no_triple():
    rows = [{"id": 1, "start_date": "2026-01-01", "end_date": ""}, {"id": 2, "start_date": "", "end_date": None}]
    g = R2rmlRowToRdf(lambda ns, ver: _R2RML, TtlLruCache(ttl_s=900, max_size=8)).build_graph(
        rows, ["id", "start_date", "end_date"], "ns", "v1"
    )
    objects = {str(o) for _, p, o in g if str(p).endswith(("start", "end"))}
    assert objects == {"2026-01-01"}


def test_cross_field_rule_does_not_compare_an_empty_string():
    rows = [
        {"id": 1, "start_date": "2026-03-01", "end_date": ""},  # '' < '2026-03-01' as text: must not flag
        {"id": 2, "start_date": "2026-03-01", "end_date": "2026-02-01"},  # a real violation
        {"id": 3, "start_date": "2026-01-01", "end_date": "2026-02-01"},
    ]
    out = _validator(_CROSS_FIELD, rules=True).validate(rows, _COLS, "ns", "v1")
    assert not out.skipped
    assert sorted({w.row for w in out.warnings}) == [1]


def test_required_value_held_as_empty_string_is_reported_missing():
    rows = [
        {"id": 1, "start_date": "2026-03-01", "end_date": ""},
        {"id": 2, "start_date": "x", "end_date": "2026-02-01"},
    ]
    out = _validator(_REQUIRED, rules=False).validate(rows, _COLS, "ns", "v1")
    assert sorted({w.row for w in out.warnings}) == [0]

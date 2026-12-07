# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Tier-3 (document/graph source) runtime SHACL validation.

Tier-3 answers from retrieved passages and produces NO rows, so the row-based
validator cannot feed it. These tests cover the graph-native path added for the
unstructured trust demo:
  - Tier3GraphToRdf: SPARQL binding rows -> rdflib data graph, with lexical-form
    term coercion (IRI / xsd:boolean / xsd:integer / xsd:decimal / plain string)
    and the one-hop cross-node neighbourhood the cross-node rule traverses.
  - RuntimeShaclValidator.validate_graph: prebuilt data graph -> ValidationOutcome
    whose warnings carry the REAL entity IRI as ``focus`` / ``focusNode``.
  - _parse_results generalization: IRI focus nodes are accepted (graph source)
    while urn:row:{N} focus nodes keep ``focus=""`` (ROW-PATH REGRESSION LOCK).
  - group_violations still counts distinct instances when the focus is an IRI.
  - Orchestrator._run_tier3_shacl_validation: records a shacl_validate step with
    violationsByGroup / shapesEvaluated and is fail-open with no graph client.

No AWS / network: the graph client is an in-memory fake returning fixed binding
rows; shapes are pinned inline turtle mirroring the published trust constraints
(range/hasValue) + the SHACL-AF cross-node rule.
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from coa_common.shacl.runtime_validator import (
    ConformanceWarning,
    RuntimeShaclValidator,
    group_violations,
)
from coa_common.shacl.shape_source import S3ConstraintsTtlSource, _parse_rules
from coa_common.shacl.tier3_graph_to_rdf import Tier3GraphToRdf
from coa_serve.orchestrator import Orchestrator
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

EX = "https://example.org/coa/trust#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
_NS = "0abff70b-6be2-4ee6-bf5a-eb315f7b0cf0"

# Published trust shapes, SPLIT by artifact exactly as production serves them:
#   constraints_shacl.ttl  -> value constraints (advanced=False plugin)
#   rules_shacl.ttl        -> SHACL-AF cross-node rule (advanced=True plugin)
# The constraints ShapeSource drops sh:sparql rules, so a single combined source
# would silently lose the cross-node rule — the split mirrors build_shacl_validator().
CONSTRAINTS_TTL = f"""
@prefix sh:   <http://www.w3.org/ns/shacl#> .
@prefix ind:  <{EX}> .
@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .

ind:ConditionalTuitionRequestShape a sh:NodeShape ;
    sh:targetClass ind:ConditionalTuitionRequest ;
    sh:property [ sh:path ind:age ; sh:minInclusive 18 ] ;
    sh:property [ sh:path ind:cumulativeGPA ; sh:minInclusive 2.5 ] ;
    sh:property [ sh:path ind:academicYearEducationTotal ; sh:maxInclusive 75000 ] ;
    sh:property [ sh:path ind:isAccredited ; sh:hasValue true ] .
"""

RULES_TTL = f"""
@prefix sh:   <http://www.w3.org/ns/shacl#> .
@prefix ind:  <{EX}> .

ind:DistributionRequestRuleShape a sh:NodeShape ;
    sh:targetClass ind:DistributionRequest ;
    sh:sparql [ sh:message "permittedUse must equal the trust's permitsTuition." ;
            sh:prefixes ind: ;
            sh:select \"\"\"SELECT $this ?value WHERE {{
                $this <{EX}permittedUse> ?value .
                $this <{EX}fromTrust> ?other_node .
                ?other_node <{EX}permitsTuition> ?other .
                FILTER (!(?value = ?other)) }}\"\"\" ] .
"""

# Binding rows a CONSTRUCT over the namespace graphs would return: 2 violating
# requests + their trust hop, and 2 conforming requests.
ROWS = [
    {"s": EX + "req-TR-1002-bad", "p": RDF_TYPE, "o": EX + "DistributionRequest"},
    {"s": EX + "req-TR-1002-bad", "p": EX + "permittedUse", "o": "true"},
    {"s": EX + "req-TR-1002-bad", "p": EX + "fromTrust", "o": EX + "TR-1002"},
    {"s": EX + "TR-1002", "p": EX + "permitsTuition", "o": "false"},
    {"s": EX + "req-TR-1003-cond-bad", "p": RDF_TYPE, "o": EX + "ConditionalTuitionRequest"},
    {"s": EX + "req-TR-1003-cond-bad", "p": EX + "age", "o": "17"},
    {"s": EX + "req-TR-1003-cond-bad", "p": EX + "cumulativeGPA", "o": "2.1"},
    {"s": EX + "req-TR-1003-cond-bad", "p": EX + "academicYearEducationTotal", "o": "90000"},
    {"s": EX + "req-TR-1003-cond-bad", "p": EX + "isAccredited", "o": "false"},
    {"s": EX + "req-TR-1001-ok", "p": RDF_TYPE, "o": EX + "DistributionRequest"},
    {"s": EX + "req-TR-1001-ok", "p": EX + "permittedUse", "o": "true"},
    {"s": EX + "req-TR-1001-ok", "p": EX + "fromTrust", "o": EX + "TR-1001"},
    {"s": EX + "TR-1001", "p": EX + "permitsTuition", "o": "true"},
]


_XSD = "http://www.w3.org/2001/XMLSchema#"


def _binding(value: str) -> dict:
    """The SPARQL JSON binding Neptune returns for a fixture value.

    Fixture rows are written as flat strings; this states the type each one is
    stored with (an IRI, a boolean, an integer, a decimal, or a plain string), the
    way the graph store reports it.
    """
    if value.startswith(("http://", "https://", "urn:")):
        return {"type": "uri", "value": value}
    if value in ("true", "false"):
        return {"type": "literal", "value": value, "datatype": _XSD + "boolean"}
    if value.lstrip("-").isdigit():
        return {"type": "literal", "value": value, "datatype": _XSD + "integer"}
    try:
        float(value)
    except ValueError:
        return {"type": "literal", "value": value}
    return {"type": "literal", "value": value, "datatype": _XSD + "decimal"}


def _as_bindings(rows: list[dict]) -> list[dict]:
    return [{k: _binding(v) for k, v in row.items()} for row in rows]


def _term_binding(term) -> dict:
    from rdflib import BNode, Literal, URIRef

    if isinstance(term, URIRef):
        return {"type": "uri", "value": str(term)}
    if isinstance(term, BNode):
        return {"type": "bnode", "value": str(term)}
    assert isinstance(term, Literal)
    out = {"type": "literal", "value": str(term)}
    if term.datatype is not None:
        out["datatype"] = str(term.datatype)
    if term.language:
        out["xml:lang"] = term.language
    return out


class FakeGraphClient:
    """In-memory graph client: records the last SPARQL and returns fixed rows."""

    def __init__(self, rows):
        self._rows = rows
        self.last_sparql = None
        self.last_max_results = None

    async def query(self, sparql, *, max_results=5000):
        self.last_sparql = sparql
        self.last_max_results = max_results
        return list(self._rows)

    async def query_bindings(self, sparql, *, max_results=5000):
        self.last_sparql = sparql
        self.last_max_results = max_results
        return _as_bindings(self._rows)[:max_results]


class SparqlEngineGraphClient:
    """Runs the adapter's ACTUAL query through rdflib's SPARQL 1.1 engine.

    Unlike ``FakeGraphClient`` (which echoes fixed rows), this seeds a quad store
    laid out like the live graph — request instances + their linked trust nodes in
    a namespace-prefixed named graph, plus one out-of-namespace graph — and
    executes the adapter-generated SELECT against it. This exercises the
    CONSTRUCT's subject-binding (the one-hop ``BIND(?mid AS ?s)`` branch) and the
    ``STRSTARTS`` namespace scoping for real, so a regression in either is caught
    here rather than only against live Neptune after deploy.
    """

    def __init__(self):
        from rdflib import Dataset, Literal, URIRef
        from rdflib.namespace import RDF, XSD

        def u(local):
            return URIRef(EX + local)

        ds = Dataset()
        g = ds.graph(URIRef(f"https://ontology-workbench.local/{_NS}/g1"))
        g.add((u("req-TR-1002-bad"), RDF.type, u("DistributionRequest")))
        g.add((u("req-TR-1002-bad"), u("permittedUse"), Literal(True, datatype=XSD.boolean)))
        g.add((u("req-TR-1002-bad"), u("fromTrust"), u("TR-1002")))
        g.add((u("TR-1002"), u("permitsTuition"), Literal(False, datatype=XSD.boolean)))
        # Out-of-namespace graph: must be excluded by STRSTARTS.
        other = ds.graph(URIRef("https://elsewhere.example/other"))
        other.add((u("req-OTHER"), RDF.type, u("DistributionRequest")))
        other.add((u("req-OTHER"), u("permittedUse"), Literal(True, datatype=XSD.boolean)))
        self._ds = ds

    async def query(self, sparql, *, max_results=5000):
        return [{"s": str(r.s), "p": str(r.p), "o": str(r.o)} for r in self._ds.query(sparql)]

    async def query_bindings(self, sparql, *, max_results=5000):
        return [
            {"s": _term_binding(r.s), "p": _term_binding(r.p), "o": _term_binding(r.o)} for r in self._ds.query(sparql)
        ]


def _graph_validator(advanced: bool = True):
    """Composite validator mirroring production: constraints + rules plugins.

    ``advanced`` is accepted for call-site compatibility but ignored — the
    composite always wires BOTH plugins (constraints advanced=False + rules
    advanced=True), which is the only configuration production serves.
    """
    from coa_common.shacl.plugins import CompositeValidator

    constraints = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: CONSTRAINTS_TTL),
        object(),
        name="shacl_constraints",
        advanced=False,
    )
    rules = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: RULES_TTL, parser=_parse_rules),
        object(),
        name="shacl_rules",
        advanced=True,
    )
    return CompositeValidator([constraints, rules])


# ── Tier3GraphToRdf adapter ──────────────────────────────────────────────


def test_adapter_builds_data_graph_from_binding_rows():
    adapter = Tier3GraphToRdf(FakeGraphClient(ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    assert len(g) == len(ROWS)


def test_adapter_coerces_lexical_terms():
    from rdflib import Literal, URIRef
    from rdflib.namespace import XSD

    adapter = Tier3GraphToRdf(FakeGraphClient(ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    req = URIRef(EX + "req-TR-1003-cond-bad")
    # integer, decimal, boolean, and IRI object all typed correctly
    assert (req, URIRef(EX + "age"), Literal("17", datatype=XSD.integer)) in g
    assert (req, URIRef(EX + "cumulativeGPA"), Literal("2.1", datatype=XSD.decimal)) in g
    assert (req, URIRef(EX + "isAccredited"), Literal(False, datatype=XSD.boolean)) in g
    bad = URIRef(EX + "req-TR-1002-bad")
    assert (bad, URIRef(EX + "fromTrust"), URIRef(EX + "TR-1002")) in g


def test_adapter_scopes_construct_to_namespace_prefix():
    client = FakeGraphClient(ROWS)
    adapter = Tier3GraphToRdf(client, max_triples=123)
    asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    assert "STRSTARTS" in client.last_sparql
    assert "https://ontology-workbench.local/ns/" in client.last_sparql
    assert client.last_max_results == 124  # one past the cap, to detect truncation


def test_adapter_slice_is_deterministically_ordered_before_limit():
    """The capped slice must be ORDER BY'd so truncation is stable.

    A bare ``LIMIT`` with no ``ORDER BY`` returns a nondeterministic subset on a
    namespace exceeding the cap, and can split an instance's triples across the
    boundary → a required property falls outside the window → SHACL reports a
    SPURIOUS violation. Assert an ``ORDER BY ?s ?p ?o`` is emitted and that it
    precedes the ``LIMIT`` (so the ordering actually governs which rows survive
    the cap, not the other way round).
    """
    client = FakeGraphClient(ROWS)
    adapter = Tier3GraphToRdf(client, max_triples=123)
    asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    sparql = client.last_sparql
    up = sparql.upper()
    assert "ORDER BY ?S ?P ?O" in up, f"slice must be ordered for a stable cap; got: {sparql}"
    assert "LIMIT" in up
    assert up.index("ORDER BY") < up.rindex("LIMIT"), (
        "ORDER BY must precede LIMIT so the cap is applied to the ordered slice"
    )


def test_adapter_fail_open_on_client_error():
    class Boom:
        async def query(self, sparql, *, max_results=5000):
            raise RuntimeError("neptune down")

        async def query_bindings(self, sparql, *, max_results=5000):
            raise RuntimeError("neptune down")

    adapter = Tier3GraphToRdf(Boom())
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    assert len(g) == 0  # empty graph, no exception


def test_adapter_construct_binds_hop_target_as_subject_via_real_sparql():
    """The one-hop branch must attach the TRUST's facts to the TRUST node.

    Runs the adapter's actual query through a real SPARQL 1.1 engine against a
    live-shaped quad store. Guards the subject-binding fix: an earlier CONSTRUCT
    SELECT-ed ``?s`` for the hop branch too, collapsing ``(trust, permitsTuition)``
    onto the request node and silently preventing the cross-node rule from
    firing. Also asserts the out-of-namespace graph is excluded by STRSTARTS.
    """
    adapter = Tier3GraphToRdf(SparqlEngineGraphClient())
    prefix = f"https://ontology-workbench.local/{_NS}"
    g = asyncio.run(adapter.build_graph(_NS, prefix))

    from rdflib import Literal, URIRef
    from rdflib.namespace import XSD

    trust = URIRef(EX + "TR-1002")
    permits = URIRef(EX + "permitsTuition")
    # The hop fact must carry the TRUST as subject — this is what lets the cross-node
    # SPARQL rule bind ?other_node <permitsTuition> ?other.
    assert (trust, permits, Literal(False, datatype=XSD.boolean)) in g
    # The out-of-namespace request must NOT appear (STRSTARTS scoping).
    assert (URIRef(EX + "req-OTHER"), None, None) not in {(s, None, None) for s, _, _ in g}
    # Full stack: these triples must drive exactly the cross-node violation.
    outcome = _graph_validator().validate_graph(g, _NS, "v1")
    sparql_viols = [w for w in outcome.warnings if w.component == "SPARQLConstraintComponent"]
    assert len(sparql_viols) == 1
    assert sparql_viols[0].focus == EX + "req-TR-1002-bad"


# ── REGRESSION LOCK: published rules TTL with NO sh:prefixes (a live bug) ──

# The PUBLISHED rules_shacl.ttl for the trust demo declares the ``ex:`` prefix
# only via turtle ``@prefix`` and uses it inside ``sh:select`` — but omits the
# ``sh:prefixes`` SHACL-AF declaration. rdflib's SPARQL parser does NOT see a
# document's ``@prefix`` lines, so the query raised ``Unknown namespace prefix :
# ex`` INSIDE pyshacl.validate, which the rules plugin caught fail-open — so the
# cross-node rule silently never fired and the trust demo stuck at 4/5.
# This is the artifact VERBATIM (prefixed sh:select, no sh:prefixes).
PUBLISHED_RULES_TTL_NO_PREFIXES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ex: <{EX}> .
ex:GeneralTuitionPermittedUseShape a sh:NodeShape ;
    rdfs:label "Tuition permitted-use (general, per-trust data)" ;
    sh:targetClass ex:DistributionRequest ;
    sh:sparql [
        sh:message "A tuition request is permitted only if its trust's instrument permits tuition." ;
        sh:select \"\"\"SELECT $this WHERE {{
            $this ex:fromTrust ?trust .
            $this ex:permittedUse ?claimed .
            ?trust ex:permitsTuition ?allowed .
            FILTER (?claimed != ?allowed) }}\"\"\" ] .
"""

# A representative Tier-3 data graph mirroring the live 156-triple shape: the
# trust T-Box (owl/rdfs class + property definitions) AND the request A-Box, with
# every object re-coerced the way Tier3GraphToRdf._term does (booleans typed).
TBOX_ABOX_ROWS = [
    # --- T-Box class/property definition triples (what bloats the live graph) ---
    {"s": EX + "DistributionRequest", "p": RDF_TYPE, "o": "http://www.w3.org/2002/07/owl#Class"},
    {"s": EX + "Trust", "p": RDF_TYPE, "o": "http://www.w3.org/2002/07/owl#Class"},
    {"s": EX + "fromTrust", "p": RDF_TYPE, "o": "http://www.w3.org/2002/07/owl#ObjectProperty"},
    {"s": EX + "permittedUse", "p": RDF_TYPE, "o": "http://www.w3.org/2002/07/owl#DatatypeProperty"},
    {"s": EX + "permitsTuition", "p": RDF_TYPE, "o": "http://www.w3.org/2002/07/owl#DatatypeProperty"},
    # --- A-Box: violating tuition request + its trust hop ---
    {"s": EX + "req-TR-1002-bad", "p": RDF_TYPE, "o": EX + "DistributionRequest"},
    {"s": EX + "req-TR-1002-bad", "p": EX + "permittedUse", "o": "true"},
    {"s": EX + "req-TR-1002-bad", "p": EX + "fromTrust", "o": EX + "TR-1002"},
    {"s": EX + "TR-1002", "p": RDF_TYPE, "o": EX + "Trust"},
    {"s": EX + "TR-1002", "p": EX + "permitsTuition", "o": "false"},
    # --- A-Box: conforming tuition request + its trust hop (must NOT fire) ---
    {"s": EX + "req-TR-1001-ok", "p": RDF_TYPE, "o": EX + "DistributionRequest"},
    {"s": EX + "req-TR-1001-ok", "p": EX + "permittedUse", "o": "true"},
    {"s": EX + "req-TR-1001-ok", "p": EX + "fromTrust", "o": EX + "TR-1001"},
    {"s": EX + "TR-1001", "p": RDF_TYPE, "o": EX + "Trust"},
    {"s": EX + "TR-1001", "p": EX + "permitsTuition", "o": "true"},
]


def test_rules_plugin_fires_cross_node_rule_without_prefixes_declaration():
    """The published rules TTL (no sh:prefixes) must still fire the cross-node rule, not raise.

    LIVE-BUG REGRESSION LOCK. Before the fix, the prefixed ``sh:select`` with no
    ``sh:prefixes`` made pyshacl raise ``Unknown namespace prefix : ex`` on the
    real graph, caught fail-open -> 0 rule violations (trust demo stuck at 4/5).
    _parse_rules now synthesizes sh:prefixes from the graph's own bindings, so the
    cross-node rule evaluates and flags exactly req-TR-1002-bad.
    """
    adapter = Tier3GraphToRdf(FakeGraphClient(TBOX_ABOX_ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    rules = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: PUBLISHED_RULES_TTL_NO_PREFIXES, parser=_parse_rules),
        object(),
        name="shacl_rules",
        advanced=True,
    )
    outcome = rules.validate_graph(g, "ns", "v1")

    # Did NOT fail open: a validator_error skip is exactly the live symptom.
    assert not outcome.skipped, f"rules plugin skipped: {outcome.reason}"
    sparql_viols = [w for w in outcome.warnings if w.component == "SPARQLConstraintComponent"]
    assert len(sparql_viols) == 1
    assert sparql_viols[0].focus == EX + "req-TR-1002-bad"


def test_parse_rules_is_idempotent_when_prefixes_already_present():
    """A rules TTL that ALREADY declares sh:prefixes must still work unchanged."""
    # RULES_TTL (module-level) already carries ``sh:prefixes ind:`` + full-IRI
    # SPARQL; the synthesis must not clobber it or double-fire.
    adapter = Tier3GraphToRdf(FakeGraphClient(TBOX_ABOX_ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    rules = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: RULES_TTL, parser=_parse_rules),
        object(),
        name="shacl_rules",
        advanced=True,
    )
    outcome = rules.validate_graph(g, "ns", "v1")
    assert not outcome.skipped
    sparql_viols = [w for w in outcome.warnings if w.component == "SPARQLConstraintComponent"]
    assert len(sparql_viols) == 1
    assert sparql_viols[0].focus == EX + "req-TR-1002-bad"


def test_composite_reaches_five_violation_baseline_with_published_rules():
    """INTEGRATION: both plugins over ONE data graph -> 5 violations (4 + 1).

    Mirrors production wiring (CompositeValidator: constraints advanced=False +
    rules advanced=True) with the PUBLISHED rules TTL that omits sh:prefixes.
    Asserts the trust demo's 5-violation baseline: 4 value constraints on
    req-TR-1003-cond-bad + 1 cross-node rule on req-TR-1002-bad. Before the
    fix the rule plugin failed open and this was 4.
    """
    from coa_common.shacl.plugins import CompositeValidator

    # Include the conditional-failing request so the 4 value constraints fire too.
    rows = TBOX_ABOX_ROWS + [
        {"s": EX + "req-TR-1003-cond-bad", "p": RDF_TYPE, "o": EX + "ConditionalTuitionRequest"},
        {"s": EX + "req-TR-1003-cond-bad", "p": EX + "age", "o": "17"},
        {"s": EX + "req-TR-1003-cond-bad", "p": EX + "cumulativeGPA", "o": "2.1"},
        {"s": EX + "req-TR-1003-cond-bad", "p": EX + "academicYearEducationTotal", "o": "90000"},
        {"s": EX + "req-TR-1003-cond-bad", "p": EX + "isAccredited", "o": "false"},
    ]
    adapter = Tier3GraphToRdf(FakeGraphClient(rows))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))

    constraints = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: CONSTRAINTS_TTL),
        object(),
        name="shacl_constraints",
        advanced=False,
    )
    rules = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: PUBLISHED_RULES_TTL_NO_PREFIXES, parser=_parse_rules),
        object(),
        name="shacl_rules",
        advanced=True,
    )
    composite = CompositeValidator([constraints, rules])
    outcome = composite.validate_graph(g, "ns", "v1")

    assert not outcome.skipped
    assert len(outcome.warnings) == 5, [w.to_dict() for w in outcome.warnings]
    sparql_viols = [w for w in outcome.warnings if w.component == "SPARQLConstraintComponent"]
    assert len(sparql_viols) == 1
    assert sparql_viols[0].focus == EX + "req-TR-1002-bad"
    # The 4 value constraints all hit the conditional-failing request.
    constraint_viols = [w for w in outcome.warnings if w.component != "SPARQLConstraintComponent"]
    assert len(constraint_viols) == 4
    assert all(w.focus == EX + "req-TR-1003-cond-bad" for w in constraint_viols)


# ── validate_graph ───────────────────────────────────────────────────────


def test_validate_graph_flags_expected_violations_with_iri_focus():
    adapter = Tier3GraphToRdf(FakeGraphClient(ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    outcome = _graph_validator(advanced=True).validate_graph(g, "ns", "v1")

    assert not outcome.skipped
    # 1 cross-node rule violation (req-TR-1002-bad) + 4 value constraints (req-TR-1003-cond-bad)
    assert len(outcome.warnings) == 5
    focuses = {w.focus for w in outcome.warnings}
    assert focuses == {EX + "req-TR-1002-bad", EX + "req-TR-1003-cond-bad"}
    # conforming instances produce no warnings
    assert EX + "req-TR-1001-ok" not in focuses


def test_validate_graph_warning_serializes_focus_node():
    adapter = Tier3GraphToRdf(FakeGraphClient(ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    outcome = _graph_validator(advanced=True).validate_graph(g, "ns", "v1")
    d = next(w.to_dict() for w in outcome.warnings)
    assert d["focusNode"].startswith(EX)
    assert "row" in d and "shape" in d


def test_validate_graph_empty_graph_skips():
    from rdflib import Graph

    outcome = _graph_validator().validate_graph(Graph(), "ns", "v1")
    assert outcome.skipped
    assert outcome.reason == "empty"


def test_validate_graph_no_shapes_skips():
    from rdflib import Graph, URIRef

    g = Graph()
    g.add((URIRef(EX + "x"), URIRef(RDF_TYPE), URIRef(EX + "DistributionRequest")))
    v = RuntimeShaclValidator(S3ConstraintsTtlSource(lambda ns, ver: ""), object(), advanced=True)
    outcome = v.validate_graph(g, "ns", "v1")
    assert outcome.skipped
    assert outcome.reason == "no_shapes"


_PLAIN_STRING_SHAPES = f"""@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ex: <{EX}> .
ex:TrustNameShape a sh:NodeShape ; sh:targetClass ex:Trust ;
  sh:property [ sh:path rdfs:label ; sh:in ( "Harrison Family Education Trust" "Cole Health and Maintenance Trust" ) ] .
ex:ColeShape a sh:NodeShape ; sh:targetNode ex:TR-1002 ;
  sh:property [ sh:path rdfs:label ; sh:hasValue "Cole Health and Maintenance Trust" ] .
"""

_LABEL_ROWS = [
    {"s": EX + "TR-1001", "p": RDF_TYPE, "o": EX + "Trust"},
    {"s": EX + "TR-1001", "p": "http://www.w3.org/2000/01/rdf-schema#label", "o": "Harrison Family Education Trust"},
    {"s": EX + "TR-1002", "p": RDF_TYPE, "o": EX + "Trust"},
    {"s": EX + "TR-1002", "p": "http://www.w3.org/2000/01/rdf-schema#label", "o": "Cole Health and Maintenance Trust"},
]


def _plain_string_validator(shapes: str) -> RuntimeShaclValidator:
    return RuntimeShaclValidator(S3ConstraintsTtlSource(lambda ns, ver: shapes), object(), advanced=False)


def test_plain_string_in_and_has_value_match_graph_strings():
    """Neptune returns a simple literal with no datatype; it is the same RDF 1.1 term as a plain "x" in a shape."""
    g = asyncio.run(
        Tier3GraphToRdf(FakeGraphClient(_LABEL_ROWS)).build_graph("ns", "https://ontology-workbench.local/ns/")
    )
    outcome = _plain_string_validator(_PLAIN_STRING_SHAPES).validate_graph(g, "ns", "v1")

    assert not outcome.skipped
    assert outcome.warnings == []


def test_plain_string_in_still_flags_a_value_outside_the_list():
    rows = [
        *_LABEL_ROWS,
        {"s": EX + "TR-1001", "p": "http://www.w3.org/2000/01/rdf-schema#label", "o": "Unknown Trust"},
    ]
    g = asyncio.run(Tier3GraphToRdf(FakeGraphClient(rows)).build_graph("ns", "https://ontology-workbench.local/ns/"))
    outcome = _plain_string_validator(_PLAIN_STRING_SHAPES).validate_graph(g, "ns", "v1")

    assert [w.focus for w in outcome.warnings] == [EX + "TR-1001"]


def test_plain_string_in_matches_an_untyped_string_row_value():
    from coa_common.shacl.row_to_rdf import _typed_literal
    from rdflib import Literal
    from rdflib.namespace import XSD

    assert _typed_literal("pending", None) == Literal("pending", datatype=XSD.string)
    assert _typed_literal(3, None) == Literal(3)


def test_string_length_constraints_are_enforced():
    """sh:minLength / sh:maxLength are per-value checks, so serve keeps and runs them."""
    shapes = f"""@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ex: <{EX}> .
ex:ShortName a sh:NodeShape ; sh:targetClass ex:Trust ; sh:property [ sh:path rdfs:label ; sh:maxLength 32 ] .
ex:LongName a sh:NodeShape ; sh:targetClass ex:Trust ; sh:property [ sh:path rdfs:label ; sh:minLength 32 ] .
"""
    g = asyncio.run(
        Tier3GraphToRdf(FakeGraphClient(_LABEL_ROWS)).build_graph("ns", "https://ontology-workbench.local/ns/")
    )
    outcome = _plain_string_validator(shapes).validate_graph(g, "ns", "v1")

    # "Harrison Family Education Trust" is 31 characters, "Cole Health and Maintenance Trust" 33.
    assert sorted((w.focus, w.component) for w in outcome.warnings) == [
        (EX + "TR-1001", "MinLengthConstraintComponent"),
        (EX + "TR-1002", "MaxLengthConstraintComponent"),
    ]


# ── group_violations with IRI-sourced rows ───────────────────────────────


def test_group_violations_counts_distinct_iri_instances():
    adapter = Tier3GraphToRdf(FakeGraphClient(ROWS))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    outcome = _graph_validator(advanced=True).validate_graph(g, "ns", "v1")
    groups = group_violations(outcome.warnings)
    # 5 distinct (shape, component) groups, each over exactly 1 instance
    assert len(groups) == 5
    assert all(grp["rowCount"] == 1 for grp in groups)


# ── ROW-PATH REGRESSION LOCK ──────────────────────────────────────────────


def test_row_focus_node_keeps_empty_focus_and_integer_row():
    """A urn:row:{N} focus must still map to row=N with focus='' (unchanged)."""
    from rdflib import Graph, Namespace, URIRef

    SH = Namespace("http://www.w3.org/ns/shacl#")
    # Synthetic pyshacl results graph: one violation on urn:row:2.
    results = Graph()
    res = URIRef("urn:result:1")
    results.add((res, SH.resultSeverity, SH.Violation))
    results.add((res, SH.focusNode, URIRef("urn:row:2")))
    results.add((res, SH.sourceConstraintComponent, SH.MinInclusiveConstraintComponent))
    results.add((res, SH.resultPath, URIRef(EX + "age")))

    warnings = RuntimeShaclValidator._parse_results(results, data_graph=None, projected_paths=None)
    assert len(warnings) == 1
    assert warnings[0].row == 2
    assert warnings[0].focus == ""  # row path never sets focus
    assert "focusNode" not in warnings[0].to_dict()


def test_conformance_warning_focus_defaults_empty():
    w = ConformanceWarning(row=0, shape="s", message="m", component="c")
    assert w.focus == ""
    assert "focusNode" not in w.to_dict()


# ── Orchestrator Tier-3 hook ──────────────────────────────────────────────


class _FakeTraverser:
    def __init__(self, client):
        self._graph = client
        self._graph_uri_template = "https://ontology-workbench.local/{namespace}"


class _FakeKnowledgeRetriever:
    def __init__(self, traverser):
        self._graph = traverser


def _orchestrator_with_graph(client, validator) -> Orchestrator:
    orch = Orchestrator.__new__(Orchestrator)
    orch._shacl_validator = validator
    orch._shacl_validation_enabled = True
    # Per-check switches, both on as in the real __init__. The off cases are
    # covered by test_orchestrator_tier3_skips_when_graph_validation_off and
    # test_orchestrator_tier3_graph_check_ignores_dr_row_switch below.
    orch._shacl_graph_validation_enabled = True
    orch._shacl_dr_validation_enabled = True
    orch._shacl_max_validation_rows = 5000
    orch._shacl_max_graph_triples = 20_000
    orch._shacl_timeout_s = 10
    orch._shacl_metrics = None
    orch._shacl_executor = None
    orch._shacl_executor_workers = 2
    # Tier-3 validation is now semaphore-gated like the row path.
    # The real __init__ creates this; this __new__-based factory must mirror it.
    orch._shacl_semaphore = asyncio.Semaphore(2)
    orch._shacl_explain_guardrail_id = ""
    orch._shacl_explain_guardrail_id_provider = None
    orch._bedrock_client = None
    orch._knowledge_retriever = _FakeKnowledgeRetriever(_FakeTraverser(client))
    return orch


def _shacl_steps(trace: TraceCollector):
    steps = [s for s in trace.steps_serializable if s.get("step") == "shacl_validate"]
    return steps


def test_orchestrator_tier3_records_shacl_step_with_groups():
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator(advanced=True))
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    detail = steps[0]["detail"]
    assert detail["violationCount"] == 5
    assert detail["shapesWithViolations"] == 5
    assert detail["source"] == "tier3-graph"
    assert len(detail["violationsByGroup"]) == 5


def test_orchestrator_tier3_skips_when_graph_validation_off():
    # Graph-check switch: when EXPLICITLY disabled, Tier-3 namespace-graph validation
    # must record a benign graph_validation_disabled skip and NOT touch the graph
    # client (no instance IRIs fetched, no pyshacl spend).
    client = FakeGraphClient(ROWS)
    orch = _orchestrator_with_graph(client, _graph_validator(advanced=True))
    orch._shacl_graph_validation_enabled = False  # operator-disabled override
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    detail = steps[0]["detail"]
    assert detail["skipReason"] == "graph_validation_disabled"
    assert detail["violationCount"] == 0
    # The graph client must not have been queried at all — the gate returns before
    # the fetch, so no SPARQL was issued (last_sparql stays None).
    assert client.last_sparql is None


def test_orchestrator_tier3_graph_check_ignores_dr_row_switch():
    # The DR row-check switch gates ONLY the Deep-Reasoning row hook. Turning it
    # off must not skip the namespace-graph check, which has its own switch.
    client = FakeGraphClient(ROWS)
    orch = _orchestrator_with_graph(client, _graph_validator(advanced=True))
    orch._shacl_dr_validation_enabled = False
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    detail = steps[0]["detail"]
    assert "skipReason" not in detail or detail["skipReason"] is None
    assert detail["violationCount"] == 5
    assert client.last_sparql is not None


def test_orchestrator_tier3_faithfulness_flags_contradictory_answer():
    # s1: the synthesized answer approves TR-1002, which has blocking violations.
    # The gate must surface answerFaithfulness.verdict == "contradictory" on the
    # shacl_validate detail so the Playground can caveat the approval.
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator(advanced=True))
    trace = TraceCollector()
    asyncio.run(
        orch._run_tier3_shacl_validation(
            namespace="ns",
            ontology_version="v1",
            trace=trace,
            explain=False,
            synthesized_answer="Request TR-1002 is approved and may proceed with the distribution.",
        )
    )
    detail = _shacl_steps(trace)[0]["detail"]
    assert detail["answerFaithfulness"]["verdict"] == "contradictory"
    assert "req-TR-1002-bad" in detail["answerFaithfulness"]["contradictingEntities"]


def test_orchestrator_tier3_faithfulness_consistent_when_answer_declines():
    # Answer correctly declines -> consistent, no false alarm.
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator(advanced=True))
    trace = TraceCollector()
    asyncio.run(
        orch._run_tier3_shacl_validation(
            namespace="ns",
            ontology_version="v1",
            trace=trace,
            explain=False,
            synthesized_answer="Request TR-1002 is declined: it fails the distribution eligibility rule.",
        )
    )
    detail = _shacl_steps(trace)[0]["detail"]
    assert detail["answerFaithfulness"]["verdict"] == "consistent"


def test_orchestrator_tier3_faithfulness_absent_without_answer():
    # No synthesized_answer passed -> unverifiable verdict still recorded (the
    # key is always present so the UI can rely on it), but never contradictory.
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator(advanced=True))
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    detail = _shacl_steps(trace)[0]["detail"]
    assert detail["answerFaithfulness"]["verdict"] == "unverifiable"


def test_orchestrator_tier3_records_observable_skip_without_graph_client():
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator(advanced=True))
    orch._knowledge_retriever = _FakeKnowledgeRetriever(None)  # no traverser
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    # No graph client => nothing to validate, but the skip is OBSERVABLE (records a
    # shacl_validate step with skipReason=empty) rather than a silent return. A
    # silent return made this exact condition undiagnosable in a live deploy.
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    assert steps[0]["detail"].get("skipReason") == "empty"


def test_orchestrator_tier3_empty_graph_records_skip():
    orch = _orchestrator_with_graph(FakeGraphClient([]), _graph_validator(advanced=True))
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    assert steps[0]["detail"].get("skipReason") == "empty"


class _GraphIriAwareClient:
    """Client that answers the named-graph-resolve query with graph IRIs and the
    main query with instance rows, so the scoped-query path can be exercised."""

    def __init__(self, graph_iris, rows):
        self._graph_iris = graph_iris
        self._rows = rows
        self.queries = []

    async def query(self, sparql, *, max_results=5000):
        self.queries.append(sparql)
        if "owl:Ontology" in sparql:  # the named_graphs_sparql resolve query
            return [{"g": g} for g in self._graph_iris]
        return list(self._rows)

    async def query_bindings(self, sparql, *, max_results=5000):
        self.queries.append(sparql)
        return _as_bindings(self._rows)[:max_results]


def test_adapter_scopes_main_query_to_constant_graph_when_iris_resolve():
    # When the namespace's named-graph IRIs resolve, the main triple query must be
    # scoped with a constant GRAPH <iri> (index-pushed) rather than a cluster-wide
    # GRAPH ?g + STRSTARTS scan, which 16.5s-ReadTimeout'd against live Neptune.
    from coa_common.shacl.tier3_graph_to_rdf import Tier3GraphToRdf

    gi = "https://ontology-workbench.local/ns/urn%3Aontology%3Aupload-d6c7bd35"
    client = _GraphIriAwareClient([gi], ROWS)
    adapter = Tier3GraphToRdf(client, max_triples=5000)
    asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    # First query resolves graph IRIs; the main query is scoped to the constant graph.
    assert "owl:Ontology" in client.queries[0]
    main = client.queries[1]
    assert f"GRAPH <{gi}>" in main
    assert "STRSTARTS" not in main  # no cluster-wide scan when scoped


def test_adapter_falls_back_to_prefix_filter_when_iris_unresolved():
    # Resolution failure (no owl:Ontology rows) must degrade to the prefix filter —
    # slow but correct — never to "no query" / no validation.
    from coa_common.shacl.tier3_graph_to_rdf import Tier3GraphToRdf

    client = _GraphIriAwareClient([], ROWS)  # resolve returns nothing
    adapter = Tier3GraphToRdf(client, max_triples=5000)
    asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    main = client.queries[1]
    assert "GRAPH ?g" in main
    assert "STRSTARTS" in main


def test_assemble_tier3_snapshots_trace_so_shacl_step_must_precede_assembly():
    # REGRESSION LOCK for the live DQ-panel-empty bug: assemble_tier3 copies
    # trace.steps into QueryResult.trace AT BUILD TIME. A shacl_validate step
    # recorded BEFORE assembly reaches the response; one recorded AFTER does not.
    # This is why _run_tier3_shacl_validation must run before assemble_tier3 in
    # BOTH Tier-3 branches (deep-reasoning + lexical).
    from coa_serve.response_assembler import ResponseAssembler

    assembler = ResponseAssembler()

    def _assemble(trace):
        return assembler.assemble_tier3(
            synthesized_answer="a",
            supporting_content=None,
            graph_context=[],
            confidence=0.5,
            trace=trace,
            namespace="ns",
        )

    # Step recorded BEFORE assembly -> present in the response trace.
    before = TraceCollector()
    before.record("shacl_validate", "success", 1, detail={"violationCount": 5})
    result_before = _assemble(before)
    assert any(getattr(s, "step", None) == "shacl_validate" for s in result_before.trace)

    # Step recorded AFTER assembly -> absent (the snapshot already happened).
    after = TraceCollector()
    result_after = _assemble(after)
    after.record("shacl_validate", "success", 1, detail={"violationCount": 5})
    assert not any(getattr(s, "step", None) == "shacl_validate" for s in result_after.trace)


# ── Tier-3 concurrency + deadline guards ─────────────
# Tier-3 pyshacl was previously UNGATED (no semaphore). It now shares the
# row path's bounded semaphore + load-shed. The Neptune fetch is bounded by
# the effective timeout = min(shacl_timeout_s, deadline.remaining_s()).


def test_tier3_shacl_sheds_when_saturated():
    # When the shared semaphore is already fully taken, a NEW Tier-3 request
    # must fast-fail as VALIDATOR_SATURATED and NOT run pyshacl / fetch the graph.
    client = FakeGraphClient(ROWS)
    orch = _orchestrator_with_graph(client, _graph_validator(advanced=True))

    async def _run():
        # Drain the 2-slot semaphore so locked() is True.
        await orch._shacl_semaphore.acquire()
        await orch._shacl_semaphore.acquire()
        assert orch._shacl_semaphore.locked()
        trace = TraceCollector()
        await orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False)
        return trace

    trace = asyncio.run(_run())
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    assert steps[0]["detail"]["skipReason"] == "validator_saturated"
    # Shed happens AFTER the cheap graph build in this path, but pyshacl never ran;
    # the honest signal is the saturated skip + zero violations.
    assert steps[0]["detail"]["violationCount"] == 0


def test_tier3_shacl_releases_slot_after_timeout():
    # A Tier-3 run that times out INSIDE the pyshacl executor must still
    # RELEASE its semaphore slot (finally:), so a subsequent validation can
    # acquire it — no slot leak. A blocked validate_graph forces the wait_for to trip.
    release = threading.Event()

    class _SlowValidator:
        """Shapes present, but validate_graph blocks past the budget."""

        plugin_names = ["shacl_constraints"]

        def has_shapes(self, namespace, ontology_version):  # noqa: ARG002
            return True

        def validate_graph(self, data_graph, namespace, ontology_version):  # noqa: ARG002
            release.wait(10)  # held past the timeout; released when the test ends
            return None

    client = FakeGraphClient(ROWS)
    orch = _orchestrator_with_graph(client, _SlowValidator())
    orch._shacl_timeout_s = 1

    async def _run():
        trace = TraceCollector()
        await orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False)
        # If the slot leaked, a permit would be gone; both must be free again.
        assert not orch._shacl_semaphore.locked()
        # And a fresh acquire must succeed immediately (no deadlock).
        await asyncio.wait_for(orch._shacl_semaphore.acquire(), timeout=0.5)
        orch._shacl_semaphore.release()
        return trace

    try:
        trace = asyncio.run(_run())
    finally:
        release.set()
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    assert steps[0]["detail"]["skipReason"] == "validator_timeout"


def test_tier3_shacl_skips_without_work_when_deadline_nearly_exhausted():
    # With almost no budget left, skip as deadline_exhausted BEFORE fetching
    # the graph — zero Neptune spend (client.last_sparql stays None).
    import time as _time

    from coa_serve.deadline import Deadline

    client = FakeGraphClient(ROWS)
    orch = _orchestrator_with_graph(client, _graph_validator(advanced=True))
    # Fully expired deadline → remaining_s() == 0 < pre-fetch floor.
    dl = Deadline(budget_s=1.0, _start=_time.monotonic() - 100.0)

    async def _run():
        trace = TraceCollector()
        await orch._run_tier3_shacl_validation(
            namespace="ns", ontology_version="v1", trace=trace, explain=False, deadline=dl
        )
        return trace

    trace = asyncio.run(_run())
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    # Its own reason, off the validator-timeout alarm.
    from coa_serve.shacl.metrics import ERROR_REASONS

    assert steps[0]["detail"]["skipReason"] == "deadline_exhausted"
    assert "deadline_exhausted" not in ERROR_REASONS
    assert client.last_sparql is None  # fetch never issued


def test_tier3_shacl_skips_no_shapes_before_fetch():
    # A namespace with NO shapes must skip NO_SHAPES before the A-Box fetch,
    # spending zero Neptune budget (client.last_sparql stays None).
    from coa_common.shacl.plugins import CompositeValidator

    client = FakeGraphClient(ROWS)
    # Empty-artifact validator → has_shapes() is False.
    empty_validator = CompositeValidator([])
    orch = _orchestrator_with_graph(client, empty_validator)

    async def _run():
        trace = TraceCollector()
        await orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False)
        return trace

    trace = asyncio.run(_run())
    steps = _shacl_steps(trace)
    assert len(steps) == 1
    assert steps[0]["detail"]["skipReason"] == "no_shapes"
    assert client.last_sparql is None  # fetch never issued


@pytest.mark.parametrize("dr_enabled", [True, False])
def test_deep_reasoning_row_hook_follows_only_the_dr_switch(dr_enabled):
    # The DR row-check switch decides whether Deep Reasoning gets the SHACL row
    # hook. The graph switch must not affect it, and turning the DR switch off
    # records a benign dr_validation_disabled skip instead of a silent absence.
    from .test_orchestrator import _deep_reasoning_orchestrator

    orch = _deep_reasoning_orchestrator()
    orch._shacl_validator = _graph_validator(advanced=True)
    orch._shacl_validation_enabled = True
    orch._shacl_graph_validation_enabled = False  # must not gate the DR row hook
    orch._shacl_dr_validation_enabled = dr_enabled
    trace = TraceCollector()
    asyncio.run(orch._run_tier3("q", "ns", trace, options={"mode": "deep-reasoning"}))

    hook = orch._agentic_retriever.resolve.call_args.kwargs["shacl_hook"]
    reasons = [s["detail"].get("skipReason") for s in _shacl_steps(trace)]
    if dr_enabled:
        assert hook is not None
        assert "dr_validation_disabled" not in reasons
    else:
        assert hook is None
        assert "dr_validation_disabled" in reasons
    # The graph check is off in both cases and reports its own skip.
    assert "graph_validation_disabled" in reasons


# ── Shape probe, permits and the graph cap ────────────────────────────────


class _RecordingSemaphore(asyncio.Semaphore):
    """Records the thread every release runs on."""

    def __init__(self, value: int) -> None:
        super().__init__(value)
        self.release_threads: list[str] = []

    def release(self) -> None:
        self.release_threads.append(threading.current_thread().name)
        super().release()


class _ProbeValidator:
    """Wraps a real validator; records where has_shapes runs and can hold it."""

    def __init__(self, inner, gate: threading.Event | None = None) -> None:
        self._inner = inner
        self._gate = gate
        self.plugin_names = getattr(inner, "plugin_names", [])
        self.probe_thread: str | None = None
        self.free_permits_during_probe: int | None = None
        self.probe_started = threading.Event()
        self.semaphore: asyncio.Semaphore | None = None

    def has_shapes(self, namespace, ontology_version):
        self.probe_thread = threading.current_thread().name
        if self.semaphore is not None:
            self.free_permits_during_probe = self.semaphore._value
        self.probe_started.set()
        if self._gate is not None:
            self._gate.wait(10)
        return self._inner.has_shapes(namespace, ontology_version)

    def validate_graph(self, data_graph, namespace, ontology_version):
        return self._inner.validate_graph(data_graph, namespace, ontology_version)


def test_tier3_shape_probe_runs_on_the_shacl_executor_behind_a_permit():
    validator = _ProbeValidator(_graph_validator(advanced=True))
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), validator)
    validator.semaphore = orch._shacl_semaphore
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=TraceCollector()))
    assert validator.probe_thread is not None and validator.probe_thread.startswith("shacl")
    assert validator.free_permits_during_probe == 1, "the probe holds one of the two permits"
    assert orch._shacl_semaphore._value == 2


def test_tier3_sheds_before_the_fetch_when_the_workers_are_busy():
    client = FakeGraphClient(ROWS)
    validator = _ProbeValidator(_graph_validator(advanced=True))
    orch = _orchestrator_with_graph(client, validator)
    orch._shacl_semaphore = asyncio.Semaphore(1)
    trace = TraceCollector()

    async def _run():
        await orch._shacl_semaphore.acquire()  # the only worker is busy
        await orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace)

    asyncio.run(_run())
    assert _shacl_steps(trace)[0]["detail"]["skipReason"] == "validator_saturated"
    assert client.last_sparql is None, "no Neptune fetch for a request that is shed"
    assert validator.probe_thread is None


def test_a_timed_out_probe_keeps_its_permit_until_it_finishes_and_releases_on_the_loop():
    gate = threading.Event()
    validator = _ProbeValidator(_graph_validator(advanced=True), gate)
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), validator)
    orch._shacl_semaphore = _RecordingSemaphore(2)
    orch._shacl_timeout_s = 1
    trace = TraceCollector()

    async def _run():
        await orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace)
        held_while_running = orch._shacl_semaphore._value
        loop_thread = threading.current_thread().name
        gate.set()
        while orch._shacl_semaphore._value < 2:
            await asyncio.sleep(0)
        return held_while_running, loop_thread

    held_while_running, loop_thread = asyncio.run(_run())
    assert _shacl_steps(trace)[0]["detail"]["skipReason"] == "validator_timeout"
    assert held_while_running == 1
    assert orch._shacl_semaphore.release_threads == [loop_thread]


def test_tier3_instances_validated_counts_every_checked_instance():
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator(advanced=True))
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace))
    detail = _shacl_steps(trace)[0]["detail"]
    assert detail["instancesValidated"] == detail["graphSubjectCount"]
    assert 0 < detail["instancesWithViolations"] <= detail["instancesValidated"]


def test_tier3_fetch_uses_the_graph_triple_cap_not_the_row_cap():
    client = FakeGraphClient(ROWS)
    orch = _orchestrator_with_graph(client, _graph_validator(advanced=True))
    orch._shacl_max_validation_rows = 10
    orch._shacl_max_graph_triples = 1234
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=TraceCollector()))
    assert "LIMIT 1235" in client.last_sparql


class _TwoGraphClient(FakeGraphClient):
    """Resolves the namespace to an ontology graph and the governed-metrics graph."""

    def __init__(self, rows, prefix: str) -> None:
        super().__init__(rows)
        from coa_common.shacl.tier3_graph_to_rdf import GOVERNED_GRAPH_SEGMENT

        self.graphs = [f"{prefix}onto", f"{prefix}{GOVERNED_GRAPH_SEGMENT}"]

    async def query(self, sparql, *, max_results=5000):
        return [{"g": g} for g in self.graphs]


@pytest.mark.parametrize("hide_governed", [True, False])
def test_tier3_fetch_leaves_the_governed_graph_out_for_a_metric_restricted_caller(hide_governed):
    prefix = "https://ontology-workbench.local/ns/"
    client = _TwoGraphClient(ROWS, prefix)
    orch = _orchestrator_with_graph(client, _graph_validator(advanced=True))
    asyncio.run(
        orch._run_tier3_shacl_validation(
            namespace="ns", ontology_version="v1", trace=TraceCollector(), hide_governed=hide_governed
        )
    )
    assert f"GRAPH <{client.graphs[0]}>" in client.last_sparql
    assert (f"GRAPH <{client.graphs[1]}>" in client.last_sparql) is not hide_governed

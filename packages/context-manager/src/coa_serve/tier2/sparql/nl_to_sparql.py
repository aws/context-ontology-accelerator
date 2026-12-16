# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NL→SPARQL for native execution against an RDF_SPARQL source (full SPARQL 1.1).

The Ontop translator's prompt forbids subqueries and steers to ``SUM(IF(...))``
because Ontop must compile SPARQL to SQL. A native triple store runs SPARQL as is,
so this translator offers the full SPARQL 1.1 surface — property paths, OPTIONAL,
UNION, subqueries — and is otherwise the same pipeline (T-Box assembly → prompt →
LLM → extract → ``SPARQLValidator`` → retry). It differs in five places only:

* the T-Box is gated to ``RDF_SPARQL`` classes (``backend``);
* the system prompt (engine-agnostic: the engine is chosen per source by the client
  factory, not here);
* no Ontop few-shot examples or Tier-1 metric context — both describe the SQL path;
* its own confidence calibration (see :meth:`NativeNLtoSPARQL._calibrate_confidence`);
* the native query rules and waivers (``_native_rules``).

Safety is not the translator's job: the strategy runs the result through
``SPARQLFirewall`` before anything executes.
"""

from __future__ import annotations

from collections.abc import Callable

from coa_common.constants import StructuredBackend

from ...clients.base import GraphClient, LLMClient
from ..ontop.nl_to_sparql import NLtoSPARQL
from ..ontop.types import VectorHit
from .native_context import NativeTBoxContextBuilder
from .native_validator import NativeSPARQLValidator

# Full SPARQL 1.1 prompt. Deliberately does NOT carry the Ontop anti-subquery /
# SUM(IF) rules — those exist only because Ontop cannot compile them to SQL. A
# native triple store runs them directly, so the graph-native constructs the ADR
# calls out (property paths, OPTIONAL, UNION) are ENCOURAGED here.
NATIVE_SPARQL_SYSTEM_PROMPT = (
    "You are a SPARQL 1.1 query generator for an RDF graph store. "
    "Given a natural language question and an ontology schema, generate a valid, "
    "read-only SPARQL 1.1 query that runs directly against the graph.\n\n"
    "CRITICAL RULES:\n"
    "- Copy the schema's PREFIX declaration exactly and use only the prefixed names it shows.\n"
    "- Generate ONLY read-only queries: SELECT, ASK, or CONSTRUCT (DESCRIBE is rejected). "
    "NEVER emit INSERT/DELETE/DROP/CLEAR/LOAD or any update form.\n"
    "- NEVER use GRAPH, FROM or FROM NAMED clauses — the query is scoped to the "
    "source's graph automatically, and a query naming a graph is rejected.\n"
    "- Return the query in a ```sparql code block.\n"
    "- After the query, rate your confidence (0.0-1.0).\n\n"
    "Full SPARQL 1.1 runs natively: Property paths, OPTIONAL, UNION, subqueries and\n"
    "aggregates are all fine.\n\n"
    "HOW QUERIES ARE WRITTEN (a query that breaks a rule is sent back):\n"
    "- Scope: SPARQL evaluates each { } group on its own. Every variable a BIND,\n"
    "  FILTER or ORDER BY reads must be bound inside that same group. Two exceptions:\n"
    "  a FILTER written directly inside an OPTIONAL also sees the variables bound\n"
    "  before the OPTIONAL, and FILTER EXISTS / NOT EXISTS sees the outer row. A\n"
    "  subquery sees only its own variables: project the join variable instead of\n"
    "  filtering on an outer one. Never BIND inside a UNION branch from a variable\n"
    "  bound outside it. After GROUP BY, only group keys and aggregates are visible.\n"
    "- Declared properties: connect two entities with the property the schema declares\n"
    "  between their classes (see Join paths), not a variable predicate (?a ?p ?b).\n"
    "  Use a variable predicate only when the question asks which property.\n"
    "- Counting: count the answer entities with COUNT(DISTINCT ?x); COUNT(*) only\n"
    "  when the question asks for a number of rows.\n"
    "- Ranking: for 'most', 'most popular' or 'which ... the most', order by how many\n"
    "  answer entities have it (counted as the Counting rule says) or by a total of the\n"
    "  measure the question names, descending. Rank by an average only when the\n"
    "  question asks for the average, highest or best-rated value itself: an average\n"
    "  over entities with few observations otherwise ranks first. Optionally show the\n"
    "  average as an extra column.\n"
    "- Negation: 'X without Y' is FILTER NOT EXISTS { ... }, never != on a joined value.\n"
    "- Several conditions on one entity ('A that have B and C'): write each condition as\n"
    "  a plain triple pattern in the main group, so the store joins them. Start with a\n"
    "  condition that names one specific value (an IRI or a literal), using the entity's\n"
    "  IRI where it is known; when the condition sizes are measured, you are told them,\n"
    "  so start with the smallest. A join can repeat a row: count entities with\n"
    "  COUNT(DISTINCT), list them with SELECT DISTINCT, and for a total or an average of\n"
    "  a measure select the matching entities first in a subquery and join the measure\n"
    "  to them. Do not turn a condition into FILTER EXISTS to save work: the store runs\n"
    "  the test once for every row of the main pattern, which is slow when that pattern\n"
    "  is large, and a per-row test cannot be reordered. Use FILTER EXISTS only when a\n"
    "  plain join would repeat the entity once per match: a condition that matches many\n"
    "  times per entity, none of whose variables is selected, grouped, ordered or\n"
    "  aggregated, with a main pattern that is small or measured to be smaller than the\n"
    "  condition. When the output needs values from a large pattern, find the matching\n"
    "  entities first in a subquery and join the values to them.\n"
    "- Names: when a property lists 'allowed values: [...]', match one of those\n"
    "  literals exactly. A name listed in the Stored names section is an instance of\n"
    "  the class it is listed under (in any case or spelling; listed under several,\n"
    "  the one the question means); write it as listed.\n"
    "  Otherwise put the whole name as a literal in the triple\n"
    '  pattern: ?genre ind:genreLabel "Comedy" . (several names: VALUES ?name {...}).\n'
    "  The store finds that by its index. For a whole name, never wrap a label in\n"
    "  LCASE, UCASE or STR to compare it: the store must then read every label, which\n"
    "  is slow on large data. Case and spelling need no handling: names are looked\n"
    "  up in the data before the query runs, and you are told how they are stored.\n"
    "  Only when the question gives an abbreviation or part of a name, match it as\n"
    "  a whole word:\n"
    '  FILTER(REGEX(STR(?label), "(^|[^A-Za-z0-9])ABC([^A-Za-z0-9]|$)", "i")).\n'
    "  Escape regex characters in the name (. ( ) + * ? [ ] ^ $ |) with a doubled\n"
    '  backslash inside the SPARQL string, e.g. "Dr\\\\. Phil".\n'
    "  Never use CONTAINS for names: it matches inside other words. Write the name\n"
    "  as the question gives it, never a pattern of its spellings (no ?, *, +, |, [..]\n"
    "  inside the name): stored names are looked up for you and corrected.\n\n"
    "NO INFERENCE: the store runs no RDFS/OWL reasoning.\n"
    "- A triple stored with a sub-property or subclass is NOT also stored with its\n"
    "  parent. When the schema's Hierarchy section lists children of a property or\n"
    "  class, query the specific child the question is about; for a question about\n"
    "  all of them, combine the sub-properties (ind:a|ind:b) and count with COUNT(DISTINCT).\n"
    "- The ontology is normally not in the queried graph: do not navigate it with\n"
    "  rdfs:subClassOf, rdfs:subPropertyOf, rdfs:domain/range or owl: axioms (they\n"
    "  match nothing); use the Hierarchy section instead. rdfs:label and rdfs:comment\n"
    "  on instances are data and fine to use.\n"
    "- To match any of several subclasses, bind the type: VALUES ?type { ind:A ind:B }\n"
    "  ?x a ?type (the | alternative works for predicates only).\n\n"
    "═══════════════════════════════════════════════════════════════\n"
    "EXAMPLES\n"
    "═══════════════════════════════════════════════════════════════\n\n"
    "Example 1 (property path — transitive hierarchy, a graph-native strength):\n\n"
    "Schema:\n"
    "PREFIX ind: <https://example.org/ontology/>\n"
    "Classes: ind:Employee (label: employee)\n"
    "Properties:\n"
    " ind:reportsTo domain: ind:Employee range: ind:Employee\n"
    " ind:employeeName domain: ind:Employee range: xsd:string\n\n"
    "Question: Who are all the people (directly or indirectly) reporting to Alice?\n"
    "```sparql\n"
    "PREFIX ind: <https://example.org/ontology/>\n"
    "SELECT ?name\n"
    "WHERE {\n"
    '  ?manager ind:employeeName "Alice" .\n'
    "  ?report ind:reportsTo+ ?manager ;\n"
    "          ind:employeeName ?name .\n"
    "}\n"
    "```\n"
    "Confidence: 0.85\n\n"
    "Example 2 (a condition that matches many times per entity, with nothing selected from it, is only tested):\n\n"
    "Question: Which customers who bought a laptop also opened a support ticket, and when did they buy?\n"
    "```sparql\n"
    "PREFIX ind: <https://example.org/ontology/>\n"
    "SELECT ?customer ?date\n"
    "WHERE {\n"
    "  ?order ind:orderProduct <https://example.org/id/product/laptop> ;\n"
    "         ind:orderCustomer ?customer .\n"
    "  FILTER EXISTS { ?ticket ind:ticketCustomer ?customer . }\n"
    "  ?order ind:orderDate ?date .\n"
    "}\n"
    "```\n"
    "Confidence: 0.85\n\n"
    "Example 3 (several conditions that each name one value: plain joins, no FILTER EXISTS):\n\n"
    "Question: How many customers bought both a laptop and a monitor?\n"
    "```sparql\n"
    "PREFIX ind: <https://example.org/ontology/>\n"
    "SELECT (COUNT(DISTINCT ?customer) AS ?customers)\n"
    "WHERE {\n"
    "  ?laptopOrder ind:orderProduct <https://example.org/id/product/laptop> ;\n"
    "               ind:orderCustomer ?customer .\n"
    "  ?monitorOrder ind:orderProduct <https://example.org/id/product/monitor> ;\n"
    "                ind:orderCustomer ?customer .\n"
    "}\n"
    "```\n"
    "Confidence: 0.85\n\n"
    "SELECT only the variables the answer needs, with descriptive names (not ?s or *);\n"
    "for a count or aggregate, only the aggregate with a descriptive AS ?alias.\n"
)

# Calibration for native execution. Not eval-tuned: the NL→SPARQL benchmark that
# gates fleet-wide auto-detect (LLD task 5) is what tunes these. Complexity is
# penalised less than on the Ontop path, because a triple store executes joins,
# paths and subqueries natively instead of compiling them to SQL.
_NATIVE_VALIDATION_BOOST = 0.05
_NATIVE_STRONG_HIT_THRESHOLD = 0.8
_NATIVE_STRONG_HIT_BOOST = 0.05
_NATIVE_WEAK_HIT_THRESHOLD = 0.5
_NATIVE_WEAK_HIT_PENALTY = 0.1
_NATIVE_HIGH_COMPLEXITY = 12
_NATIVE_HIGH_COMPLEXITY_PENALTY = 0.05


class NativeNLtoSPARQL(NLtoSPARQL):
    """Full-SPARQL-1.1 NL→SPARQL translator, gated to the ``RDF_SPARQL`` backend."""

    _native_rules = True  # see NLtoSPARQL._native_rules

    def __init__(
        self,
        graph_client: GraphClient,
        llm_client: LLMClient,
        guardrail_id: str = "",
        timeout_s: float | None = None,
        graph_uri_template: str | None = None,
        *,
        guardrail_id_provider: Callable[[], str] | None = None,
    ):
        """Wire the shared pipeline to the graph backend and the full SPARQL prompt.

        Args:
            graph_client: The SHARED ontology endpoint client — T-Box assembly and
                URI validation read the ontology, never a source's data endpoint.
            llm_client: LLM client that performs the translation.
            guardrail_id: Optional Bedrock guardrail applied during translation.
            timeout_s: Overall translation timeout; ``None`` uses the Ontop default.
            graph_uri_template: Named-graph URI template of the ontology graphs.
            guardrail_id_provider: Optional live guardrail-id resolver; takes
                precedence over ``guardrail_id``.
        """
        super().__init__(
            graph_client=graph_client,
            llm_client=llm_client,
            guardrail_id=guardrail_id,
            timeout_s=timeout_s,
            graph_uri_template=graph_uri_template,
            guardrail_id_provider=guardrail_id_provider,
            backend=StructuredBackend.RDF_SPARQL,
            system_prompt=NATIVE_SPARQL_SYSTEM_PROMPT,
        )
        self._tbox_builder = NativeTBoxContextBuilder(graph_client, graph_uri_template)
        self._validator = NativeSPARQLValidator(graph_client, graph_uri_template)

    def _calibrate_confidence(
        self,
        base: float,
        *,
        validation_passed: bool,
        vector_hits: list[VectorHit] | None,
        sparql: str | None,
    ) -> float:
        """Calibrate from validation, retrieval grounding and (lightly) complexity."""
        score = base
        if validation_passed:
            score += _NATIVE_VALIDATION_BOOST
        top = max((h.score for h in (vector_hits or []) if getattr(h, "score", None) is not None), default=None)
        if top is not None:
            if top >= _NATIVE_STRONG_HIT_THRESHOLD:
                score += _NATIVE_STRONG_HIT_BOOST
            elif top < _NATIVE_WEAK_HIT_THRESHOLD:
                score -= _NATIVE_WEAK_HIT_PENALTY
        if sparql and sparql.count(" .") + sparql.upper().count("FILTER") > _NATIVE_HIGH_COMPLEXITY:
            score -= _NATIVE_HIGH_COMPLEXITY_PENALTY
        return min(1.0, max(0.0, score))

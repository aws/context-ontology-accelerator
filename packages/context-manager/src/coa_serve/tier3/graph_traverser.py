# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph traversal for entity context enrichment.

Performs 1-2 hop SPARQL traversal from entity URIs found in routing
vector hits.  Returns entities and their relationships for context
assembly.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from urllib.parse import quote

import structlog
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, WORKBENCH_DEFINED_BY

from ..clients.base import GraphClient
from ..deadline import Deadline
from ..namespace_language import current_label_preference, row_label
from ..query_utils import (
    _MAX_INLINED_GRAPHS,
    MAX_QUERY_CODEPOINTS,
    MAX_SEARCH_TOKEN_CODEPOINTS,
    SPARQL_PREFIXES,
    build_query_search_plan,
    escape_sparql_string_literal,
    get_graph_uri_template,
    graph_scoped_body,
    is_semantic_search_token,
    named_graphs_sparql,
    namespace_graph_prefix,
    normalize_label_match_text,
    validate_namespace,
)

_GOVERNED_GRAPH_SEGMENT = quote(GOVERNED_METRICS_ONTOLOGY_ID, safe="")
"""The last segment of a namespace's governed-metrics graph URI (``{prefix}{namespace}/{segment}``)."""

logger = structlog.get_logger(__name__)

# Safety gate for a keyword before it is interpolated into a SPARQL string
# literal (``CONTAINS(LCASE(?label), "…")`` in _build_label_query).
#
# ``_build_label_query`` escapes backslash and double-quote; a raw line terminator
# would still end a SPARQL short string literal, so control characters are
# rejected. The length bound (in characters) is a cost guard on the query.
_UNSAFE_ENTITY_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
# URI safety gate for SPARQL <uri> interpolation. Permits the '#' fragment
# separator — ontology class/property URIs are of the form
# "https://.../pcinsurance#Claim", and '#' is a legal URI character that is
# safe inside a <...> IRI ref. The genuinely dangerous characters for IRI-ref
# injection (whitespace, angle brackets, quotes, braces, pipe, backslash,
# caret, backtick) remain excluded.
#
# Mirrors ``TraversalStartUri`` in ``serve.smithy`` (the GraphTraverse ``startUri``
# contract); ``test_graph_traverse_contract`` fails if the two drift. Matched with
# ``fullmatch`` — ``match`` + ``$`` would accept a trailing newline.
_SAFE_URI_RE = re.compile(r"^https?://[^\s<>\"{}|\\^`;]+$|^urn:[a-zA-Z0-9][a-zA-Z0-9._:-]*$")
# ``TraversalStartUri`` @length(max: 2048).
MAX_TRAVERSAL_URI_LENGTH = 2048


def is_traversable_uri(uri: object) -> bool:
    """Whether ``uri`` is safe to interpolate as a ``<…>`` IRI ref in a hop query."""
    return isinstance(uri, str) and len(uri) <= MAX_TRAVERSAL_URI_LENGTH and bool(_SAFE_URI_RE.fullmatch(uri))


_MAX_TRAVERSAL_RESULTS = 50
# Row cap for the URI-hop query. Its 8 UNION arms emit one row per domain/range
# relationship per seed, so the cap must exceed the distinct-entity target;
# _GRAPH_QUERY_TIMEOUT_S bounds worst-case cost.
_MAX_HOP_RESULTS = 300
_GRAPH_QUERY_TIMEOUT_S = 15.0

# ── GraphTraverse (the public API, ``traverse_graph``) ──────────────────────────
# One edge query per depth, so a fixed per-query timeout would multiply by
# ``maxDepth``. The whole traversal shares this budget instead, which stays under
# the 29 s REST ceiling.
_API_TRAVERSAL_BUDGET_S = 25.0
# Below this much budget a further query cannot usefully finish.
_MIN_QUERY_BUDGET_S = 1.0
# Frontier entities per edge query. Each becomes a ``VALUES`` entry, so this
# bounds one query; a larger frontier is expanded in several queries, so no
# admitted entity is left unexpanded.
_FRONTIER_BATCH_SIZE = 50
# Backstop on named-graph resolution: a namespace holds one graph per published
# ontology.
_MAX_NAMESPACE_GRAPHS = 50
# Relationships returned per entity the caller asked for, with a floor so
# ``maxResults: 1`` still shows a node's edges. The ceiling keeps the response
# under the ~6 MB transport limit: 5,000 relationships with ~150-character IRIs
# are about 3 MB.
_RELATIONSHIPS_PER_REQUESTED_ENTITY = 20
_MIN_API_RELATIONSHIPS = 50
_MAX_API_RELATIONSHIPS = 5_000
# Label and type rows read for the returned entities and predicates.
_MAX_METADATA_ROWS = 10_000
# Followed by default: every predicate except these. ``rdf:type`` would link every
# instance to its class, ``rdfs:label`` objects are literals, and the ontology
# engine writes ``definedBy`` from every class and property to the one ontology node.
_NON_RELATIONSHIP_PREDICATES = (
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#type",
    "http://www.w3.org/2000/01/rdf-schema#label",
    WORKBENCH_DEFINED_BY,
)
# Vocabulary terms are never traversed to. The inducer writes ``rdfs:range xsd:*``
# for every column, so following ``xsd:string`` would join every string column of
# every table; ``owl:Thing`` and ``rdfs:Class`` are hubs in the same way.
_VOCABULARY_NAMESPACES = (
    "http://www.w3.org/2001/XMLSchema#",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "http://www.w3.org/2000/01/rdf-schema#",
    "http://www.w3.org/2002/07/owl#",
)
# A lone surrogate passes the IRI pattern but cannot be encoded into the query.
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _is_interpolable(iri: object) -> bool:
    """Whether ``iri`` can go into a ``<...>`` IRI ref of a GraphTraverse query.

    ``is_traversable_uri`` plus no control characters: its pattern admits
    U+0001 to U+0008, which would make the query a syntax error rather than a
    value that matches nothing. A lone surrogate is refused for the same reason:
    the query cannot be encoded to send.
    """
    return is_traversable_uri(iri) and not _UNSAFE_ENTITY_RE.search(str(iri)) and not _SURROGATE_RE.search(str(iri))


def _is_vocabulary(iri: str) -> bool:
    """Whether ``iri`` is an XSD, RDF, RDFS or OWL term, which a traversal never visits."""
    return iri.startswith(_VOCABULARY_NAMESPACES)


def _relationship_cap(max_results: int) -> int:
    """Most relationships a GraphTraverse request that asked for ``max_results`` entities returns."""
    return max(_MIN_API_RELATIONSHIPS, min(_MAX_API_RELATIONSHIPS, max_results * _RELATIONSHIPS_PER_REQUESTED_ENTITY))


@dataclass(frozen=True)
class GraphEntity:
    """A graph entity returned by traversal.

    Attributes:
        uri: Stable IRI identifying the entity.
        label: Human-readable entity label.
        type: Class IRI or other type identifier when known.
        relationships: Canonical outgoing relationships discovered by traversal.
        properties: String-valued graph-context properties. The reserved
            ``supportingStatements`` value is a JSON-encoded string array and
            must be handled through the graph-context helpers.
    """

    uri: str
    label: str
    type: str
    relationships: tuple[dict, ...] = ()
    properties: dict[str, str] = field(default_factory=dict)


class GraphTraverser:
    """Neptune graph traversal for entity context enrichment."""

    def __init__(self, graph_client: GraphClient, graph_uri_template: str | None = None):
        """Bind the graph client and named-graph URI template for traversal.

        Args:
            graph_client: Graph client used to query entity relationships.
            graph_uri_template: Optional named-graph URI template; a default is
                resolved when None.
        """
        self._graph = graph_client
        self._graph_uri_template = get_graph_uri_template(graph_uri_template)

    async def traverse(
        self, query: str, namespace: str, entities: list[str] | None = None, *, hide_governed: bool = False
    ) -> list[GraphEntity]:
        """Keyword-based traversal: finds entities whose labels match extracted query terms.

        ``hide_governed`` leaves the governed-metrics graph out, for a caller whose grant declares ``allowedMetrics``.
        """
        validate_namespace(namespace)

        if not self._graph_uri_template:
            logger.warning("graph_traverser_no_template", namespace=namespace)
            return []

        if not entities:
            search_plan = build_query_search_plan(query, max_count=5)
            safe_entities = self._sanitize_entities(list(search_plan.terms))
            safe_containers = self._sanitize_containers(list(search_plan.containers))
        else:
            safe_entities = self._sanitize_entities(entities)
            safe_containers = []
        if not safe_entities and not safe_containers:
            logger.info(
                "graph_traverse_no_search_candidates",
                namespace=namespace,
                query_length=len(query),
                explicit_entity_count=len(entities or []),
            )
            return []

        sparql = self._build_label_query(namespace, safe_entities, safe_containers, hide_governed=hide_governed)
        results = await asyncio.wait_for(self._graph.query(sparql), timeout=_GRAPH_QUERY_TIMEOUT_S)
        parsed = self._parse_results(results)
        if len(results) >= _MAX_TRAVERSAL_RESULTS:
            # The row cap was reached, so Neptune's row order decided which matches
            # survived. Mirrors the count logging traverse_from_uris already does.
            logger.info(
                "graph_traverse_results_truncated",
                namespace=namespace,
                limit=_MAX_TRAVERSAL_RESULTS,
                term_count=len(safe_entities),
                container_count=len(safe_containers),
                entity_count=len(parsed),
            )
        return parsed

    async def traverse_from_uris(
        self, uris: list[str], namespace: str, max_hops: int = 2, *, hide_governed: bool = False
    ) -> list[GraphEntity]:
        """URI-based hop traversal: 1-2 hops outward from known entity URIs.

        ``hide_governed`` leaves the governed-metrics graph out, for a caller whose grant declares ``allowedMetrics``.
        """
        validate_namespace(namespace)

        if not self._graph_uri_template:
            logger.warning("graph_traverser_no_template", namespace=namespace)
            return []

        safe_uris = [u for u in uris if is_traversable_uri(u)]
        if not safe_uris:
            logger.info("graph_traverse_uris_all_rejected", namespace=namespace, in_count=len(uris))
            return []

        sparql = self._build_hop_query(namespace, safe_uris[:10], max_hops, hide_governed=hide_governed)
        results = await asyncio.wait_for(self._graph.query(sparql), timeout=_GRAPH_QUERY_TIMEOUT_S)
        parsed = self._parse_hop_results(results)
        logger.info(
            "graph_traverse_from_uris_done",
            namespace=namespace,
            seed_count=len(safe_uris),
            row_count=len(results),
            entity_count=len(parsed),
        )
        return parsed

    async def traverse_graph(
        self,
        start_uri: str,
        namespace: str,
        *,
        max_hops: int = 2,
        direction: str = "both",
        relationship_filter: tuple[str, ...] = (),
        max_results: int = 100,
        hide_governed: bool = False,
    ) -> list[GraphEntity]:
        """Breadth-first traversal from ``start_uri`` for the GraphTraverse API.

        Each depth expands every entity the previous depth admitted, and the walk
        stops at ``max_results`` entities or the relationship cap. Queries name the
        namespace's graphs as ``GRAPH <iri>`` blocks and order rows before every
        ``LIMIT``, so the same request returns the same entities.

        Args:
            start_uri: The entity to start from; it is not returned itself.
            namespace: Namespace whose named graphs may be read.
            max_hops: Depth, 1 to 5.
            direction: ``outgoing``, ``incoming`` or ``both``.
            relationship_filter: Predicate IRIs to follow, or empty for all but
                ``rdf:type``, ``rdfs:label`` and ``definedBy``. A filter with no
                usable IRI returns nothing.
            max_results: Most entities to discover.
            hide_governed: Leave the governed-metrics graph out.

        Returns:
            The discovered entities in breadth-first order, each carrying the
            relationships found when it was reached.

        Raises:
            TimeoutError: The traversal budget ran out before the traversal ended.
        """
        validate_namespace(namespace)

        if not self._graph_uri_template:
            logger.warning("graph_traverser_no_template", namespace=namespace)
            return []
        if not _is_interpolable(start_uri):
            return []
        predicates = tuple(dict.fromkeys(iri for iri in relationship_filter if _is_interpolable(iri)))
        if relationship_filter and not predicates:
            logger.info("graph_traverse_relationship_filter_unmatchable", namespace=namespace)
            return []

        deadline = Deadline.from_budget(_API_TRAVERSAL_BUDGET_S)
        prefix = self._graph_uri_prefix(namespace)
        graph_chunks = await self._namespace_graph_chunks(namespace, prefix, deadline, hide_governed=hide_governed)
        if not graph_chunks:
            return []

        relationship_cap = _relationship_cap(max_results)
        visited = {start_uri}
        discovered: list[str] = []
        # Directed edge -> the returned entity it is reported under.
        edges: dict[tuple[str, str, str], str] = {}
        frontier = [start_uri]
        for depth in range(1, max_hops + 1):
            if not frontier or len(discovered) >= max_results or len(edges) >= relationship_cap:
                break
            rows: list[dict] = []
            for start in range(0, len(frontier), _FRONTIER_BATCH_SIZE):
                batch = frontier[start : start + _FRONTIER_BATCH_SIZE]
                rows.extend(
                    await self._run_chunked(
                        lambda graphs, batch=batch: self._build_edge_query(
                            prefix, graphs, batch, direction, predicates, limit=relationship_cap + len(edges)
                        ),
                        graph_chunks,
                        deadline,
                        sort_key=lambda row: (row["frontier"], row["neighbour"], row["predicate"], row["way"]),
                        stage=f"edge query at depth {depth}",
                    )
                )
            rows.sort(key=lambda row: (row["frontier"], row["neighbour"], row["predicate"], row["way"]))
            new = sorted(
                {
                    row["neighbour"]
                    for row in rows
                    if row["neighbour"] not in visited
                    and _is_interpolable(row["neighbour"])
                    and not _is_vocabulary(row["neighbour"])
                }
            )
            admitted = new[: max_results - len(discovered)]
            visited.update(admitted)
            for row in rows:
                frontier_uri, neighbour = row["frontier"], row["neighbour"]
                if neighbour not in visited or len(edges) >= relationship_cap:
                    continue
                source, target = (frontier_uri, neighbour) if row["way"] == "out" else (neighbour, frontier_uri)
                holder = neighbour if neighbour != start_uri else frontier_uri
                key = (source, row["predicate"], target)
                if holder != start_uri and key not in edges:
                    edges[key] = holder
            # An entity whose every edge came after the relationship cap was reached
            # is not returned.
            holders = set(edges.values())
            admitted = [uri for uri in admitted if uri in holders]
            discovered.extend(admitted)
            frontier = admitted

        if not discovered:
            return []
        # A predicate the store returned is interpolated only if it is safe; another
        # keeps its edge with an empty label.
        predicates_seen = (predicate for _, predicate, _ in edges if _is_interpolable(predicate))
        resources = list(dict.fromkeys([start_uri, *discovered, *predicates_seen]))
        metadata_rows = await self._run_chunked(
            lambda graphs: self._build_metadata_query(prefix, graphs, resources),
            graph_chunks,
            deadline,
            sort_key=lambda row: (row["resource"], row.get("type", ""), row.get("label", ""), row.get("labelLang", "")),
            stage="label lookup",
        )
        if len(metadata_rows) >= _MAX_METADATA_ROWS:
            logger.info("graph_traverse_label_rows_capped", namespace=namespace, limit=_MAX_METADATA_ROWS)
        preference = current_label_preference()
        labels: dict[str, list[tuple[str, str]]] = {}
        types: dict[str, list[str]] = {}
        for row in metadata_rows:
            label = row_label(row, "label")
            if label[0]:
                labels.setdefault(row["resource"], []).append(label)
            if row.get("type"):
                types.setdefault(row["resource"], []).append(row["type"])

        def label_of(uri: str) -> str:
            return preference.pick(labels.get(uri, []))

        held: dict[str, list[dict]] = {}
        for (source, predicate, target), holder in edges.items():
            held.setdefault(holder, []).append(
                {
                    "source_uri": source,
                    "source_label": label_of(source),
                    "predicate_uri": predicate,
                    "predicate_label": label_of(predicate),
                    "target_uri": target,
                    "target_label": label_of(target),
                }
            )
        logger.info(
            "graph_traverse_api_done",
            namespace=namespace,
            max_hops=max_hops,
            direction=direction,
            filtered=bool(predicates),
            entity_count=len(discovered),
            relationship_count=len(edges),
        )
        return [
            GraphEntity(
                uri=uri,
                label=label_of(uri),
                type=min(types.get(uri, [""])),
                relationships=tuple(held.get(uri, [])),
            )
            for uri in discovered
        ]

    async def _namespace_graph_chunks(
        self, namespace: str, prefix: str, deadline: Deadline, *, hide_governed: bool
    ) -> list[list[str]]:
        """Resolve the namespace's named graphs, in groups ``graph_scoped_body`` inlines.

        These are the graphs that declare an ``owl:Ontology``, plus the
        governed-metrics graph unless ``hide_governed``. A graph under the prefix
        with neither is not read.

        Each group stays within the number of graphs that helper names as constants,
        so it never falls back to the cluster-wide ``GRAPH ?g`` + ``STRSTARTS`` form
        that pinned Neptune's CPU at 99% on a ~30-namespace cluster. Every IRI is
        re-checked against the namespace prefix, because these become the scope of
        every later query.
        """
        rows = await self._run_query(
            named_graphs_sparql(prefix, limit=_MAX_NAMESPACE_GRAPHS + 1), deadline, stage="graph resolution"
        )
        if len(rows) > _MAX_NAMESPACE_GRAPHS:
            raise RuntimeError(f"Namespace has more than {_MAX_NAMESPACE_GRAPHS} ontology graphs")
        graphs = sorted(
            {
                str(row.get("g", ""))
                for row in rows
                if str(row.get("g", "")).startswith(prefix) and _is_interpolable(str(row.get("g", "")))
            }
        )
        # The metric service writes the governed-metrics graph without an
        # ``owl:Ontology`` subject, so resolution never finds it. It has a fixed
        # IRI under the prefix, which is named as a constant like the others.
        governed = f"{prefix}{_GOVERNED_GRAPH_SEGMENT}"
        if hide_governed:
            graphs = [iri for iri in graphs if iri != governed]
        elif governed not in graphs and _is_interpolable(governed):
            graphs = sorted([*graphs, governed])
        if not graphs:
            logger.info("graph_traverse_no_published_graph", namespace=namespace)
        return [graphs[index : index + _MAX_INLINED_GRAPHS] for index in range(0, len(graphs), _MAX_INLINED_GRAPHS)]

    async def _run_chunked(self, build, graph_chunks, deadline: Deadline, *, sort_key, stage: str) -> list[dict]:
        """Run one query per graph group and merge the rows in ``sort_key`` order."""
        rows: list[dict] = []
        for graphs in graph_chunks:
            rows.extend(await self._run_query(build(graphs), deadline, stage=stage))
        return sorted(rows, key=sort_key)

    async def _run_query(self, sparql: str, deadline: Deadline, *, stage: str) -> list[dict]:
        """Run one query inside the traversal's remaining budget."""
        remaining = deadline.remaining_s()
        if remaining < _MIN_QUERY_BUDGET_S:
            raise TimeoutError(f"Graph traversal budget exhausted before the {stage}")
        return await asyncio.wait_for(self._graph.query(sparql), timeout=min(_GRAPH_QUERY_TIMEOUT_S, remaining))

    @staticmethod
    def _build_edge_query(
        prefix: str,
        graphs: list[str],
        frontier: list[str],
        direction: str,
        predicates: tuple[str, ...],
        *,
        limit: int,
    ) -> str:
        """One hop from ``frontier``: the edges ``direction`` follows, in a stable order."""
        outgoing = '{ ?frontier ?predicate ?neighbour . BIND("out" AS ?way) }'
        incoming = '{ ?neighbour ?predicate ?frontier . BIND("in" AS ?way) }'
        hop = {"outgoing": outgoing, "incoming": incoming}.get(
            direction, f"{outgoing}\n            UNION\n            {incoming}"
        )
        if predicates:
            predicate_filter = f"FILTER(?predicate IN ({', '.join(f'<{iri}>' for iri in predicates)}))"
        else:
            predicate_filter = (
                f"FILTER(?predicate NOT IN ({', '.join(f'<{iri}>' for iri in _NON_RELATIONSHIP_PREDICATES)}))"
            )
        vocabulary_filter = " && ".join(f'!STRSTARTS(STR(?neighbour), "{ns}")' for ns in _VOCABULARY_NAMESPACES)
        body = f"""            VALUES ?frontier {{ {" ".join(f"<{uri}>" for uri in frontier)} }}
            {hop}
            FILTER(isIRI(?neighbour))
            FILTER({vocabulary_filter})
            {predicate_filter}"""
        return f"""{SPARQL_PREFIXES}
        SELECT DISTINCT ?frontier ?predicate ?neighbour ?way
        WHERE {{
{graph_scoped_body(body, prefix, graphs)}
        }}
        ORDER BY STR(?frontier) STR(?neighbour) STR(?predicate) ?way
        LIMIT {int(limit)}
        """

    @staticmethod
    def _build_metadata_query(prefix: str, graphs: list[str], resources: list[str]) -> str:
        """Labels (with language) and types of ``resources``, in a stable order."""
        # ``VALUES`` sits inside each ``GRAPH`` block, as in the edge query, so the
        # lookup is bound to these resources rather than to every label triple.
        values = f"            VALUES ?resource {{ {' '.join(f'<{uri}>' for uri in resources)} }}"
        label_body = f"{values}\n            ?resource rdfs:label ?label ."
        type_body = f"{values}\n            ?resource a ?type ."
        return f"""{SPARQL_PREFIXES}
        SELECT DISTINCT ?resource ?label (LANG(?label) AS ?labelLang) ?type
        WHERE {{
          {{
{graph_scoped_body(label_body, prefix, graphs)}
          }}
          UNION
          {{
{graph_scoped_body(type_body, prefix, graphs)}
          }}
        }}
        ORDER BY STR(?resource) COALESCE(STR(?type), "") COALESCE(STR(?label), "") COALESCE(LANG(?label), "")
        LIMIT {_MAX_METADATA_ROWS}
        """

    @staticmethod
    def _sanitize_entities(entities: list[str]) -> list[str]:
        """Keep bounded semantic keywords that are safe in a SPARQL literal.

        Rejects on danger (control characters, line separators, over-length)
        rather than on an ASCII allowlist. A candidate must also contain an
        actual letter or number so punctuation-, emoji-, underscore-, or
        extender-only values cannot consume query budget. Quote and backslash
        remain valid inside a semantic term and are escaped by
        :meth:`_build_label_query`.

        Normalization is shared with :func:`extract_query_entities` and mirrors
        the stored-label comparison, ``LCASE(?label)``. In particular, this is
        ``lower()``, not ``casefold()`` or a query-only NFC/NFKC transform.
        """
        out: list[str] = []
        for entity in entities:
            folded = normalize_label_match_text(entity)
            if not folded or len(folded) > MAX_SEARCH_TOKEN_CODEPOINTS:
                continue
            if _UNSAFE_ENTITY_RE.search(folded) or not is_semantic_search_token(folded):
                continue
            out.append(folded)
        return out

    @staticmethod
    def _sanitize_containers(containers: list[str]) -> list[str]:
        """Keep reverse-containment haystacks that are safe in a SPARQL literal.

        A container is the query itself rather than a segmented token, so
        :data:`MAX_SEARCH_TOKEN_CODEPOINTS` deliberately does not apply — that bound
        exists to keep a single needle cheap, and enforcing it here would discard
        exactly the long no-space clauses reverse containment serves. The length is
        already bounded by :data:`MAX_QUERY_CODEPOINTS` at every ingress, which is
        re-asserted here because this method also runs for internal callers.
        """
        out: list[str] = []
        for container in containers:
            folded = normalize_label_match_text(container)
            if not folded or len(folded) > MAX_QUERY_CODEPOINTS:
                continue
            if _UNSAFE_ENTITY_RE.search(folded) or not is_semantic_search_token(folded):
                continue
            out.append(folded)
        return out

    def _graph_uri_prefix(self, namespace: str) -> str:
        """Build namespace graph URI prefix for STRSTARTS filtering.

        Neptune 1.2.0+ uses prefix-index matching for STRSTARTS on named graphs,
        so performance is comparable to exact GRAPH <uri> for small graph counts
        per namespace (typically <20). LIMIT clauses and _GRAPH_QUERY_TIMEOUT_S
        bound worst-case latency.
        """
        return namespace_graph_prefix(self._graph_uri_template, namespace)

    def _build_label_query(
        self, namespace: str, terms: list[str], containers: list[str] | None = None, *, hide_governed: bool = False
    ) -> str:
        forward_filters = [f'CONTAINS(LCASE(?label), "{escape_sparql_string_literal(term)}")' for term in terms]
        # ``STR()`` is required on the reverse arm and not on the forward one:
        # SPARQL argument compatibility accepts CONTAINS(lang-tagged, simple) but
        # rejects CONTAINS(simple, lang-tagged) as a type error, which FILTER then
        # swallows as false. Without STR() every ``@ja``/``@th`` label would be
        # invisible to reverse containment. STRLEN keeps a one-character label from
        # matching any query that happens to contain that character.
        reverse_filters = [
            f'(STRLEN(STR(?label)) >= 2 && CONTAINS("{escape_sparql_string_literal(container)}", LCASE(STR(?label))))'
            for container in containers or []
        ]
        filters = " || ".join(forward_filters + reverse_filters)
        graph_uri_prefix = self._graph_uri_prefix(namespace)
        # Ordering is for DETERMINISM only, deliberately not for relevance. The two
        # arms want opposite orders — a forward match is most specific when the
        # label is SHORTEST (an exact hit), a reverse match when the label is
        # LONGEST (a short one may have matched by straddling a word boundary) — so
        # any single sort key demotes one of them. ?entity keeps truncation reproducible
        # across identical requests without claiming a relevance order the query
        # cannot express.
        return f"""
        SELECT ?entity ?label (LANG(?label) AS ?labelLang) ?type
               ?sourceUri ?sourceLabel (LANG(?sourceLabel) AS ?sourceLabelLang)
               ?predicateUri ?predicateLabel (LANG(?predicateLabel) AS ?predicateLabelLang)
               ?targetUri ?targetLabel (LANG(?targetLabel) AS ?targetLabelLang)
        WHERE {{
          GRAPH ?g {{
            ?entity rdfs:label ?label ;
                    a ?type .
            FILTER({filters})
            OPTIONAL {{
              ?entity ?predicateUri ?targetUri .
              ?targetUri rdfs:label ?targetLabel .
              BIND(?entity AS ?sourceUri)
              BIND(?label AS ?sourceLabel)
              OPTIONAL {{ ?predicateUri rdfs:label ?predicateLabel . }}
            }}
          }}
          FILTER(STRSTARTS(STR(?g), "{graph_uri_prefix}")){_unless_governed_hidden(hide_governed)}
        }}
        ORDER BY ?entity
        LIMIT {_MAX_TRAVERSAL_RESULTS}
        """

    def _build_hop_query(self, namespace: str, uris: list[str], max_hops: int, *, hide_governed: bool = False) -> str:
        values_clause = " ".join(f"<{uri}>" for uri in uris)
        graph_uri_prefix = self._graph_uri_prefix(namespace)

        # Induced (schema-only / T-Box) ontologies link classes through property
        # nodes (`P rdfs:domain ClassA`, `P rdfs:range ClassB`), not direct
        # ?seed→?class triples. So the arms surface the property nodes attached to
        # the seed as ?entity results, with each property's domain/range targets as a
        # directed relationship, mirroring the keyword path. The direct-edge arms
        # cover ontologies that DO carry labelled class→class triples.
        dr = "(rdfs:domain|rdfs:range)"

        # ── 1-hop arms: the seed's immediate neighborhood ──────────────────
        # Cover both what the seed IS (property or class) and the direct
        # class→class edges a non-induced ontology may carry.
        arms = [
            # Seed IS a property node (the common case — the ontology vector
            # search returns mostly property URIs): emit the seed property as
            # ?entity with its own domain/range class targets as relationships.
            f"""{{
              ?seed {dr} ?anyClass .
              BIND(?seed AS ?entity)
              ?entity rdfs:label ?label .
              OPTIONAL {{ ?entity a ?type . }}
              OPTIONAL {{
                ?entity ?predicateUri ?targetUri .
                FILTER(?predicateUri IN (rdfs:domain, rdfs:range))
                BIND(?entity AS ?sourceUri)
              }}
            }}""",
            # Seed-as-property → its domain/range CLASSES, emitted as entities so
            # the class neighborhood is present (with the seed property as the
            # linking relationship back). Capture the ACTUAL predicate.
            """{
              ?seed ?predicateUri ?entity .
              FILTER(?predicateUri IN (rdfs:domain, rdfs:range))
              ?entity rdfs:label ?label .
              OPTIONAL { ?entity a ?type . }
              BIND(?seed AS ?sourceUri)
              BIND(?entity AS ?targetUri)
            }""",
            # Seed IS a class: property nodes whose domain/range is the seed
            # class. Emit the property as ?entity with its domain/range targets.
            f"""{{
              ?entity {dr} ?seed .
              ?entity rdfs:label ?label .
              OPTIONAL {{ ?entity a ?type . }}
              OPTIONAL {{
                ?entity ?predicateUri ?targetUri .
                FILTER(?predicateUri IN (rdfs:domain, rdfs:range))
                BIND(?entity AS ?sourceUri)
              }}
            }}""",
            # Direct outgoing edge (non-induced ontologies with class→class triples).
            """{
              ?seed ?predicateUri ?entity .
              ?entity rdfs:label ?label .
              OPTIONAL { ?entity a ?type . }
              BIND(?seed AS ?sourceUri)
              BIND(?entity AS ?targetUri)
            }""",
            # Direct incoming edge.
            """{
              ?entity ?predicateUri ?seed .
              ?entity rdfs:label ?label .
              OPTIONAL { ?entity a ?type . }
              BIND(?entity AS ?sourceUri)
              BIND(?seed AS ?targetUri)
            }""",
        ]

        # ── 2-hop arms: the seed's class neighborhood + those classes' own
        # properties (parity with the keyword path's breadth). Only when
        # max_hops >= 2 so a 1-hop caller gets a lighter, tighter query. ──────
        if max_hops >= 2:
            arms += [
                # Sibling properties of the seed-property's domain/range classes.
                f"""{{
              ?seed {dr} ?sharedClass .
              ?entity {dr} ?sharedClass .
              FILTER(?entity != ?seed)
              ?entity rdfs:label ?label .
              OPTIONAL {{ ?entity a ?type . }}
              OPTIONAL {{
                ?entity ?predicateUri ?targetUri .
                FILTER(?predicateUri IN (rdfs:domain, rdfs:range))
                BIND(?entity AS ?sourceUri)
              }}
            }}""",
                # Bridged classes: the class on the far side of a property that
                # also touches the seed, emitted as its own ?entity with the
                # bridging property as its relationship back (actual predicate).
                f"""{{
              ?bridge {dr} ?seed .
              ?bridge ?predicateUri ?entity .
              FILTER(?predicateUri IN (rdfs:domain, rdfs:range))
              ?entity rdfs:label ?label .
              OPTIONAL {{ ?entity a ?type . }}
              FILTER(?entity != ?seed)
              BIND(?bridge AS ?sourceUri)
              BIND(?entity AS ?targetUri)
            }}""",
                # Property nodes of the bridged classes: for each class reachable
                # from the seed via a bridging property, also emit ITS property
                # nodes (full class+property neighborhood parity), each with its
                # own domain/range targets as relationships.
                f"""{{
              ?bridge {dr} ?seed .
              ?bridge {dr} ?nbrClass .
              FILTER(?nbrClass != ?seed)
              ?entity {dr} ?nbrClass .
              ?entity rdfs:label ?label .
              OPTIONAL {{ ?entity a ?type . }}
              OPTIONAL {{
                ?entity ?predicateUri ?targetUri .
                FILTER(?predicateUri IN (rdfs:domain, rdfs:range))
                BIND(?entity AS ?sourceUri)
              }}
            }}""",
            ]

        union_body = " UNION ".join(arms)
        # LIMIT bounds the OUTPUT rows, not the intermediate join the 2-hop arms
        # build first, so on a very large induced ontology the join can still be
        # expensive. That worst case is capped by _GRAPH_QUERY_TIMEOUT_S (query
        # aborted at 15s); the seed set is already capped at 10 URIs, keeping the
        # common case cheap.
        return f"""
        SELECT ?entity ?label (LANG(?label) AS ?labelLang) ?type
               ?sourceUri ?sourceLabel (LANG(?sourceLabel) AS ?sourceLabelLang)
               ?predicateUri ?predicateLabel (LANG(?predicateLabel) AS ?predicateLabelLang)
               ?targetUri ?targetLabel (LANG(?targetLabel) AS ?targetLabelLang)
        WHERE {{
          GRAPH ?g {{
            VALUES ?seed {{ {values_clause} }}
            {union_body}
            OPTIONAL {{ ?sourceUri rdfs:label ?sourceLabel . }}
            OPTIONAL {{ ?predicateUri rdfs:label ?predicateLabel . }}
            OPTIONAL {{ ?targetUri rdfs:label ?targetLabel . }}
          }}
          FILTER(STRSTARTS(STR(?g), "{graph_uri_prefix}")){_unless_governed_hidden(hide_governed)}
        }} LIMIT {_MAX_HOP_RESULTS}
        """

    def _parse_results(self, results: list[dict]) -> list[GraphEntity]:
        return _group_entities(results)

    def _parse_hop_results(self, results: list[dict]) -> list[GraphEntity]:
        return _group_entities(results)


def _unless_governed_hidden(hide: bool) -> str:
    """A FILTER leaving the namespace's governed-metrics graph out when ``hide``; else nothing (the text unchanged)."""
    if not hide:
        return ""
    return f'\n          FILTER(!STRENDS(STR(?g), "/{_GOVERNED_GRAPH_SEGMENT}"))'


def _group_entities(results: list[dict]) -> list[GraphEntity]:
    """Fold traversal rows into one :class:`GraphEntity` per entity URI.

    A resource with several ``rdfs:label`` values arrives once per label (and a
    related node once per ITS labels). Labels are collected per URI and chosen
    with the request's namespace-language preference, so the chosen label does
    not depend on row order and no entity or relationship is dropped for its
    language. Entities keep first-seen order; each directed
    ``(source, predicate, target)`` relationship appears once — the induced graph
    often carries the same domain/range triple twice, and a property can bridge
    to several classes. Each relationship carries full directed provenance
    (source/predicate/target URIs and labels) so the supporting-content contract
    can represent and cite it.
    """
    preference = current_label_preference()
    types: dict[str, str] = {}
    labels: dict[str, list[tuple[str, str]]] = {}
    # Per entity: directed-triple identity -> accumulated label candidates for
    # each endpoint, preserving first-seen order of the triples.
    rels: dict[str, dict[tuple[str, str, str], dict[str, list[tuple[str, str]]]]] = {}
    for row in results:
        uri = row.get("entity", "")
        if not uri:
            continue
        if uri not in types:
            types[uri] = row.get("type", "")
            labels[uri] = []
            rels[uri] = {}
        elif not types[uri] and row.get("type"):
            types[uri] = row["type"]
        label = row_label(row, "label")
        if label[0]:
            labels[uri].append(label)
        source_uri = row.get("sourceUri")
        predicate_uri = row.get("predicateUri")
        target_uri = row.get("targetUri")
        if source_uri and predicate_uri and target_uri:
            identity = (source_uri, predicate_uri, target_uri)
            endpoint_labels = rels[uri].setdefault(identity, {"source": [], "predicate": [], "target": []})
            for role, variable in (
                ("source", "sourceLabel"),
                ("predicate", "predicateLabel"),
                ("target", "targetLabel"),
            ):
                candidate = row_label(row, variable)
                if candidate[0]:
                    endpoint_labels[role].append(candidate)
    return [
        GraphEntity(
            uri=uri,
            label=preference.pick(labels[uri]),
            type=types[uri],
            relationships=tuple(
                {
                    "source_uri": source,
                    "source_label": preference.pick(endpoint_labels["source"]),
                    "predicate_uri": predicate,
                    "predicate_label": preference.pick(endpoint_labels["predicate"]),
                    "target_uri": target,
                    "target_label": preference.pick(endpoint_labels["target"]),
                }
                for (source, predicate, target), endpoint_labels in rels[uri].items()
            ),
        )
        for uri in types
    ]

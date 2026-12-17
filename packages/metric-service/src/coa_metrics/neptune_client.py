# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Neptune SPARQL client for :GovernedMetric subclass CRUD.

Each metric is an owl:Class that is rdfs:subClassOf :GovernedMetric in the
namespace's ontology named graph — the same named graph used by the
ontology-engine for classes and properties.

Graph URI scheme (identical to ontology-engine):
  {NDB_GRAPH_URI_BASE}/{namespace}/{percent-encoded ontology_id}

The ontology_id for governed metrics is the shared constant
``GOVERNED_METRICS_ONTOLOGY_ID`` from ``coa_common``.

Uses SigV4 IAM auth and httpx for transport.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlparse

import boto3
import botocore.auth
import botocore.awsrequest
import httpx
import structlog
from coa_common import GOVERNED_METRICS_ONTOLOGY_ID
from coa_common.constants import URN_PREFIX, governed_envelope_graph
from coa_common.fragment_contract import FragmentSpec
from coa_common.read_deadline import check_read_deadline

logger = structlog.get_logger(__name__)

# What the store keeps as an IRI; the plan digest filters concepts the same way (import_plan_payload).
IRI_PREFIXES: tuple[str, ...] = ("http://", "https://", "urn:")

NEPTUNE_ENDPOINT = os.getenv("NEPTUNE_ENDPOINT", "")
NEPTUNE_REGION = os.getenv("AWS_REGION", "us-east-1")
NEPTUNE_TIMEOUT = float(os.getenv("NEPTUNE_TIMEOUT", "30"))
# Split timeout: fast connect (TCP/TLS handshake), NEPTUNE_TIMEOUT read budget.
NEPTUNE_HTTP_TIMEOUT = httpx.Timeout(connect=2.0, read=NEPTUNE_TIMEOUT, write=NEPTUNE_TIMEOUT, pool=NEPTUNE_TIMEOUT)


COA = f"urn:{URN_PREFIX}:"
OWL = "http://www.w3.org/2002/07/owl#"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
SKOS = "http://www.w3.org/2004/02/skos/core#"
XSD = "http://www.w3.org/2001/XMLSchema#"
COA_VOCAB = f"urn:{URN_PREFIX}:vocab#"
WRITE_TOKEN = COA_VOCAB + "writeToken"
"""A metric subject's mark of the write that created it, while that writer may still need to undo it."""
GOVERNED_NAME = COA_VOCAB + "governedName"
"""The name a governed metric object holds, beside its envelope, so a metric-store write can refuse it."""

DEFAULT_NAMESPACE = os.getenv("DYNAMODB_DEFAULT_NAMESPACE", "default")


def _resolve_graph_base() -> str:
    """Return the base URL under which per-namespace graph URIs live."""
    base = os.getenv("NDB_GRAPH_URI_BASE", "").strip().rstrip("/")
    if base:
        return base
    legacy = os.getenv("NDB_GRAPH_URI", "").strip()
    if legacy:
        if "/graph/" in legacy:
            legacy = legacy.rsplit("/graph/", 1)[0]
        return legacy.rstrip("/")
    return "https://ontology-workbench.local"


def _envelope_graph(namespace: str) -> str:
    """The namespace's governed envelope graph (coa_common.constants.governed_envelope_graph)."""
    return governed_envelope_graph(namespace or DEFAULT_NAMESPACE)


def _named_graph(namespace: str) -> str:
    """Return the named graph URI for the governed-metrics ontology in a namespace.

    Uses the same scheme as ontology-engine:
    {base}/{namespace}/{percent-encoded ontology_id}
    """
    ns = namespace or DEFAULT_NAMESPACE
    return f"{_resolve_graph_base()}/{ns}/{quote(GOVERNED_METRICS_ONTOLOGY_ID, safe='')}"


def _metric_uri(namespace: str, name: str) -> str:
    """Return the URI for a metric within a namespace."""
    return f"{COA}{namespace}:metric:{name}"


_IRI_FORBIDDEN = re.compile(r'[\s<>"{}|\\^`]')
_IRI_CONTROL = re.compile(r"[\x00-\x20]")


class InvalidMetricDefinitionError(ValueError):
    """A metric cannot be represented safely as deterministic SPARQL."""


class MetricNameTakenError(Exception):
    """A create wrote nothing: another writer took the name since the caller's checks."""


def is_storable_metric_name(name: str) -> bool:
    """Whether ``name`` can name a stored metric: no character a SPARQL IRI reference forbids (incl. #x00-#x20)."""
    return bool(name) and not _IRI_FORBIDDEN.search(name) and not _IRI_CONTROL.search(name)


def _iri(s: str) -> str:
    """Render a string as a SPARQL IRI reference <uri> with injection protection."""
    if not isinstance(s, str) or not s:
        raise InvalidMetricDefinitionError("IRI must be a non-empty string")
    if _IRI_FORBIDDEN.search(s):
        raise InvalidMetricDefinitionError(f"URI contains characters forbidden in IRI references: {s!r}")
    return f"<{s}>"


def _resolved_class_uri(value: object, binding_type: object) -> str:
    """Validate one Neptune URI binding against the metric write-path contract."""
    if binding_type != "uri" or not isinstance(value, str):
        raise ValueError("ontology resolver class binding must contain a URI value")
    parsed = urlparse(value)
    is_http_uri = parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    urn_parts = parsed.path.split(":", 1) if parsed.scheme == "urn" else []
    is_urn = len(urn_parts) == 2 and all(urn_parts)
    if not is_http_uri and not is_urn:
        raise ValueError("ontology resolver returned an unsupported class URI")
    try:
        _iri(value)
    except InvalidMetricDefinitionError as exc:
        raise ValueError("ontology resolver returned a malformed class URI") from exc
    return value


# SPARQL decodes \uXXXX and \UXXXXXXXX before it parses (§19.2), even right after an escaped backslash: an escaped
# backslash followed by u or U (``\\u`` in the query text) would decode the text after it.
_ESCAPED_BACKSLASH_THEN_U = re.compile(r"(\\\\)([uU][0-9A-Fa-f]*)")


def _codepoints(text: str) -> str:
    return "".join("\\u" + format(ord(char), "04X") for char in text)


def _esc(s: str) -> str:
    r"""Escape a SPARQL string literal per SPARQL 1.1 §19.7.

    The letter after a stored backslash, and the hex digits that follow it, are each written as a 4-digit codepoint
    escape, so no escape is ever followed by a hex digit. The 8-digit form isn't used: Neptune refuses a \UXXXXXXXX
    escape in a string literal, and with it the whole update. A 4-digit escape followed by four more hex digits isn't
    used either: rdflib, the store the unit tests run on, reads it as an 8-digit one.
    """
    escaped = _ESCAPED_BACKSLASH_THEN_U.sub(lambda m: m.group(1) + _codepoints(m.group(2)), s.replace("\\", "\\\\"))
    return escaped.replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def _literal(value: str) -> str:
    """A SPARQL string literal of ``value``.

    The one way the metric store writes a literal (an injection guard, a source scan in
    ``test_governed_store`` refuses any other).
    """
    return '"' + _esc(value) + '"'


def _sign(method: str, url: str, body: str | bytes) -> dict[str, str]:
    """Return SigV4 headers for a Neptune HTTP request."""
    credentials = boto3.Session().get_credentials()
    if credentials is None:
        raise RuntimeError("AWS credentials not available")
    creds = credentials.get_frozen_credentials()
    req = botocore.awsrequest.AWSRequest(method=method, url=url, data=body)
    botocore.auth.SigV4Auth(creds, "neptune-db", NEPTUNE_REGION).add_auth(req)
    return dict(req.headers.items())


def _sparql_query(query: str) -> dict[str, Any]:
    """Execute a SPARQL SELECT/ASK query and return the JSON result."""
    if not NEPTUNE_ENDPOINT:
        raise RuntimeError("NEPTUNE_ENDPOINT not set")
    url = f"{NEPTUNE_ENDPOINT.rstrip('/')}/sparql"
    body = urlencode({"query": query})
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/sparql-results+json",
    }
    headers.update(_sign("POST", url, body))
    t0 = time.perf_counter()
    remaining = check_read_deadline()
    timeout = (
        NEPTUNE_HTTP_TIMEOUT
        if remaining is None
        else httpx.Timeout(min(NEPTUNE_TIMEOUT, remaining), connect=min(2.0, remaining))
    )
    with httpx.Client(timeout=timeout) as client:
        check_read_deadline()
        resp = client.post(url, content=body, headers=headers)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            logger.error(
                "SPARQL query failed", status=resp.status_code, elapsed_ms=round(elapsed_ms), response=resp.text[:1000]
            )
            resp.raise_for_status()
        logger.debug("SPARQL query", elapsed_ms=round(elapsed_ms), body_bytes=len(body))
        return resp.json()


def _sparql_update(update: str) -> None:
    """Execute a SPARQL UPDATE (INSERT/DELETE)."""
    if not NEPTUNE_ENDPOINT:
        raise RuntimeError("NEPTUNE_ENDPOINT not set")
    url = f"{NEPTUNE_ENDPOINT.rstrip('/')}/sparql"
    body = urlencode({"update": update})
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    headers.update(_sign("POST", url, body))
    t0 = time.perf_counter()
    with httpx.Client(timeout=NEPTUNE_HTTP_TIMEOUT) as client:
        resp = client.post(url, content=body, headers=headers)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            logger.error(
                "SPARQL update failed", status=resp.status_code, elapsed_ms=round(elapsed_ms), response=resp.text[:1000]
            )
            resp.raise_for_status()
        logger.debug("SPARQL update", elapsed_ms=round(elapsed_ms), body_bytes=len(body))


@dataclass
class MetricDialect:
    """A single dialect + expression pair."""

    dialect: str
    expression: str


@dataclass
class MetricAiContext:
    """AI context for metric discoverability."""

    synonyms: list[str] = field(default_factory=list)
    instructions: str = ""
    examples: list[str] = field(default_factory=list)


@dataclass
class MetricDefinition:
    """Full metric definition as stored in Neptune."""

    name: str
    description: str
    expression_dialects: list[MetricDialect]
    data_source_id: str
    source_table: str
    default_time_grain: str | None = None
    unit: str | None = None
    return_type: str | None = None
    ai_context: MetricAiContext | None = None
    ontology_concepts: list[str] = field(default_factory=list)
    defined_by: str | None = None
    effective_from: str | None = None
    fragment: FragmentSpec | None = None
    # Display-only label (MetricLabel). Stored on ``vocab#displayLabel``, never
    # on rdfs:label or SKOS: Tier 1 lists metrics by rdfs:label and Tier 2 reads
    # skos:altLabel as synonyms, and nothing may match on the label.
    label: str | None = None


# ── Metric property parsing ─────────────────────────────────────────────

# Predicates whose literal value is stored as-is, keyed to the MetricDefinition field.
_LITERAL_METRIC_PROPERTIES: dict[str, str] = {
    RDFS + "comment": "description",
    COA_VOCAB + "dataSourceId": "data_source_id",
    COA_VOCAB + "sourceTable": "source_table",
    COA_VOCAB + "defaultTimeGrain": "default_time_grain",
    COA_VOCAB + "unit": "unit",
    COA_VOCAB + "returnType": "return_type",
    COA_VOCAB + "definedBy": "defined_by",
    COA_VOCAB + "effectiveFrom": "effective_from",
}


def _parse_structured_property(predicate: str, value: str, props: dict[str, Any]) -> None:
    """Decode a JSON-valued metric property (dialects, aiContext, fragmentSpec) into ``props``.

    Unrecognized predicates are ignored.
    """
    if predicate == COA_VOCAB + "expressionDialects":
        dialects_raw = json.loads(value)
        props["expression_dialects"] = [
            MetricDialect(dialect=d["dialect"], expression=d["expression"]) for d in dialects_raw
        ]
    elif predicate == COA_VOCAB + "aiContext":
        ai_raw = json.loads(value)
        props["ai_context"] = MetricAiContext(
            synonyms=ai_raw.get("synonyms", []),
            instructions=ai_raw.get("instructions", ""),
            examples=ai_raw.get("examples", []),
        )
    elif predicate == COA_VOCAB + "fragmentSpec":
        try:
            props["fragment"] = FragmentSpec.from_json(value)
        except ValueError as exc:
            # One skewed record must not make get/list/export fail for the whole
            # namespace: surface the metric without its fragment and log it, unnamed,
            # since a reader parses a metric before the caller's grant screens it.
            logger.warning("metric_fragment_unparseable", error=type(exc).__name__)


# ── Neptune Metric Client ───────────────────────────────────────────────


def _base_vocabulary_triples() -> list[str]:
    """The :GovernedMetric base class and :governedMetricFor property, as N-Triples-style lines."""
    governed_metric_uri = COA_VOCAB + "GovernedMetric"
    return [
        f"{_iri(governed_metric_uri)} {_iri(RDF + 'type')} {_iri(OWL + 'Class')} .",
        f"{_iri(governed_metric_uri)} {_iri(RDFS + 'label')} {_literal('Governed Metric')} .",
        f"{_iri(governed_metric_uri)} {_iri(RDFS + 'comment')}"
        f" {_literal('Base class for all governed business metrics.')} .",
        # Declare governedMetricFor as an owl:ObjectProperty
        f"{_iri(COA_VOCAB + 'governedMetricFor')} {_iri(RDF + 'type')} {_iri(OWL + 'ObjectProperty')} .",
        f"{_iri(COA_VOCAB + 'governedMetricFor')} {_iri(RDFS + 'label')} {_literal('governed metric for')} .",
        (
            f"{_iri(COA_VOCAB + 'governedMetricFor')} {_iri(RDFS + 'comment')}"
            f" {_literal('Links a GovernedMetric to the OWL class it measures.')} ."
        ),
        f"{_iri(COA_VOCAB + 'governedMetricFor')} {_iri(RDFS + 'domain')} {_iri(governed_metric_uri)} .",
        f"{_iri(COA_VOCAB + 'governedMetricFor')} {_iri(RDFS + 'range')} {_iri(OWL + 'Class')} .",
    ]


class MetricNeptuneClient:
    """SPARQL client for metric CRUD operations in Neptune.

    Metrics live in the same per-ontology named graph scheme as
    ontology-engine classes/properties. The ontology_id is
    ``GOVERNED_METRICS_ONTOLOGY_ID``.
    """

    def __init__(self) -> None:
        """Initialize the client with an empty per-namespace seeding cache."""
        self._seeded_namespaces: set[str] = set()

    def _ensure_base_vocabulary(self, namespace: str) -> None:
        """Ensure the :GovernedMetric base OWL class exists in the namespace graph."""
        if namespace in self._seeded_namespaces:
            return

        graph = _named_graph(namespace)
        governed_metric_uri = COA_VOCAB + "GovernedMetric"

        ask_query = f"""
        ASK {{
          GRAPH {_iri(graph)} {{
            {_iri(governed_metric_uri)} {_iri(RDF + "type")} {_iri(OWL + "Class")} .
          }}
        }}
        """
        result = _sparql_query(ask_query)
        if result.get("boolean", False):
            self._seeded_namespaces.add(namespace)
            return

        seed_triples = _base_vocabulary_triples()
        sparql = f"INSERT DATA {{ GRAPH {_iri(graph)} {{\n  {chr(10).join(seed_triples)}\n}} }}"
        _sparql_update(sparql)
        self._seeded_namespaces.add(namespace)
        logger.info("Seeded GovernedMetric base class", namespace=namespace)

    def resolve_class_uris(self, namespace: str, concept_names: list[str]) -> list[str]:
        """Resolve class names/labels to full URIs by querying all namespace graphs.

        For each concept name: if it's already a valid IRI (starts with http/https/urn),
        use it as-is. Otherwise, batch-search for owl:Class entities with matching
        rdfs:label, skos:prefLabel or skos:altLabel across all named graphs under
        this namespace prefix. A class whose rdfs:label matches wins over a class
        that matches only by prefLabel or altLabel.

        Returns resolved URIs (unresolvable names are dropped with a warning).
        """
        if not concept_names:
            return []

        resolved: list[str] = []
        to_resolve: list[str] = []

        for concept in concept_names:
            if not concept:
                continue
            if concept.startswith(IRI_PREFIXES):
                _iri(concept)
                resolved.append(concept)
            else:
                to_resolve.append(concept)

        if not to_resolve:
            return resolved

        # Batch resolution via VALUES clause. Query/response failures must
        # propagate so callers do not checkpoint a definition with silently
        # dropped ontology links during a Neptune outage.
        #
        # Labels match by lexical form: a concept "空調設備" must resolve a class
        # labelled "空調設備"@ja. Joining the plain VALUES literal on
        # ``rdfs:label ?label`` directly would compare RDF terms, and a
        # language-tagged literal is a different term from the plain one. A class
        # may also be named by a synonym (``skos:prefLabel`` / ``skos:altLabel``).
        # ``?rank`` puts rdfs:label matches first, and ORDER BY makes the first
        # class per label deterministic when labels collide.
        ns_prefix = f"{_resolve_graph_base()}/{namespace}/"
        values = " ".join(_literal(label) for label in to_resolve)
        query = f"""
        SELECT ?label ?cls ?rank WHERE {{
          VALUES ?label {{ {values} }}
          GRAPH ?g {{
            ?cls {_iri(RDF + "type")} {_iri(OWL + "Class")} .
            {{ ?cls {_iri(RDFS + "label")} ?classLabel . BIND(0 AS ?rank) }}
            UNION
            {{ ?cls {_iri(SKOS + "prefLabel")} ?classLabel . BIND(1 AS ?rank) }}
            UNION
            {{ ?cls {_iri(SKOS + "altLabel")} ?classLabel . BIND(2 AS ?rank) }}
          }}
          FILTER(STRSTARTS(STR(?g), {_literal(ns_prefix)}))
          FILTER(STR(?classLabel) = ?label)
        }}
        ORDER BY ?label ?rank STR(?cls)
        """
        result = _sparql_query(query)
        bindings = result["results"]["bindings"]
        if not isinstance(bindings, list):
            raise ValueError("ontology concept query bindings must be a list")
        found: dict[str, tuple[str, str]] = {}
        ambiguous: dict[str, set[str]] = {}
        for binding in bindings:
            label = binding["label"]["value"]
            class_binding = binding["cls"]
            if not isinstance(class_binding, dict):
                raise ValueError("ontology resolver class binding must be an object")
            class_uri = _resolved_class_uri(class_binding.get("value"), class_binding.get("type"))
            rank = binding.get("rank", {}).get("value", "0")
            if label not in found:
                found[label] = (class_uri, rank)
            elif found[label][1] == rank and found[label][0] != class_uri:
                ambiguous.setdefault(label, {found[label][0]}).add(class_uri)
        for label, candidates in ambiguous.items():
            logger.warning(
                "ontology_concept_ambiguous",
                concept=label,
                chosen=found[label][0],
                candidates=sorted(candidates),
                namespace=namespace,
            )
        for label in to_resolve:
            if label in found:
                resolved.append(found[label][0])
            else:
                logger.warning("ontology_concept_not_found", concept=label, namespace=namespace)

        return resolved

    def validate_metric_definition(self, namespace: str, metric: MetricDefinition) -> None:
        """Validate the complete local write shape without performing Neptune I/O."""
        self._build_triples(namespace, metric)

    def create_metric(
        self, namespace: str, metric: MetricDefinition, keep_token: bool = False, token: str | None = None
    ) -> str:
        """Write the metric's triples while its name is free and answer the write's token.

        Nothing is written, and ``MetricNameTakenError`` raised, when another writer took the name meanwhile.

        The name is free when no metric of that name is stored and no governed metric holds it. Both are checked in
        the insert itself, the governed side by the name the governed store writes beside each metric it stores (a
        governed metric an earlier build stored, before it wrote that name, is checked only by the callers' own read
        of the governed names). So a concurrent writer's metric is never merged into. With ``keep_token`` the subject
        keeps the token, for ``delete_written`` and ``holds_token``, until ``release_token``; ``token`` names it (a
        queued import's own, so a replay knows its earlier write). Once stored, a token that can't be dropped is
        logged and left: the metric is stored either way.
        """
        graph, uri = _iri(_named_graph(namespace)), _iri(_metric_uri(namespace, metric.name))
        token = token or uuid.uuid4().hex
        triples = [*self._build_triples(namespace, metric), f"{uri} {_iri(WRITE_TOKEN)} {_literal(token)} ."]
        self._ensure_base_vocabulary(namespace)
        free = (
            f"FILTER NOT EXISTS {{ GRAPH {graph} {{ {uri} ?p ?o }} }} "
            f"FILTER NOT EXISTS {{ GRAPH {_iri(_envelope_graph(namespace))} "
            f"{{ ?governed {_iri(GOVERNED_NAME)} {_literal(metric.name)} }} }}"
        )
        _sparql_update(f"INSERT {{ GRAPH {graph} {{\n  {chr(10).join(triples)}\n}} }}\nWHERE {{ {free} }}")
        if not self._written(namespace, metric.name, token):
            raise MetricNameTakenError(metric.name)
        if not keep_token:
            try:
                self.release_token(namespace, metric.name, token)
            except Exception as exc:  # the metric is stored: a token left behind only marks its first write
                logger.warning("metric_token_not_released", namespace=namespace, name=metric.name, error=str(exc))
        logger.info("Metric created", namespace=namespace, name=metric.name)
        return token

    def insert_metric(self, namespace: str, metric: MetricDefinition) -> None:
        """Main's create: the metric's triples in one INSERT DATA, the callers having checked that the name is free."""
        graph = _named_graph(namespace)
        triples = self._build_triples(namespace, metric)
        self._ensure_base_vocabulary(namespace)
        _sparql_update(f"INSERT DATA {{ GRAPH {_iri(graph)} {{\n  {chr(10).join(triples)}\n}} }}")
        logger.info("Metric created", namespace=namespace, name=metric.name)

    def _written(self, namespace: str, name: str, token: str) -> bool:
        """Whether the insert carrying ``token`` landed; a check that fails is asked once more before it raises."""
        try:
            return self.holds_token(namespace, name, token)
        except Exception as exc:
            logger.warning("metric_write_check_retried", namespace=namespace, name=name, error=type(exc).__name__)
            return self.holds_token(namespace, name, token)

    def has_metric(self, namespace: str, name: str) -> bool:
        """Whether a metric named ``name`` is stored: one ASK, without reading its definition."""
        graph, uri = _iri(_named_graph(namespace)), _iri(_metric_uri(namespace, name))
        return bool(_sparql_query(f"ASK {{ GRAPH {graph} {{ {uri} ?p ?o }} }}").get("boolean"))

    def holds_token(self, namespace: str, name: str, token: str) -> bool:
        """Whether the stored metric ``name`` is still the write ``token`` names."""
        graph, uri = _iri(_named_graph(namespace)), _iri(_metric_uri(namespace, name))
        return bool(
            _sparql_query(f"ASK {{ GRAPH {graph} {{ {uri} {_iri(WRITE_TOKEN)} {_literal(token)} }} }}").get("boolean")
        )

    def release_token(self, namespace: str, name: str, token: str) -> None:
        """Drop a write's token: the metric is its writer's for good."""
        graph, uri = _iri(_named_graph(namespace)), _iri(_metric_uri(namespace, name))
        _sparql_update(f"DELETE DATA {{ GRAPH {graph} {{ {uri} {_iri(WRITE_TOKEN)} {_literal(token)} }} }}")

    def delete_written(self, namespace: str, name: str, token: str) -> None:
        """Delete the metric only while it is still the write ``token`` names: another writer's update stays."""
        graph, uri = _iri(_named_graph(namespace)), _iri(_metric_uri(namespace, name))
        _sparql_update(
            f"DELETE {{ GRAPH {graph} {{ {uri} ?p ?o }} }} "
            f"WHERE {{ GRAPH {graph} {{ {uri} {_iri(WRITE_TOKEN)} {_literal(token)} . {uri} ?p ?o }} }}"
        )

    def get_metric(self, namespace: str, name: str) -> MetricDefinition | None:
        """Read a single metric from Neptune. Returns None if not found."""
        graph = _named_graph(namespace)
        uri = _metric_uri(namespace, name)
        query = f"""
        SELECT ?p ?o WHERE {{
          GRAPH {_iri(graph)} {{
            {_iri(uri)} ?p ?o .
          }}
        }}
        """
        result = _sparql_query(query)
        bindings = result.get("results", {}).get("bindings", [])
        if not bindings:
            return None
        return self._parse_metric(name, bindings)

    def list_metrics(
        self,
        namespace: str,
        data_source_id: str | None = None,
        source_table: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MetricDefinition]:
        """List metrics in a namespace with optional filters."""
        names = self.list_metric_names(
            namespace, limit, offset, data_source_id=data_source_id, source_table=source_table
        )
        return [metric for name in names if (metric := self.get_metric(namespace, name)) is not None]

    def get_metrics_bulk(self, namespace: str, names: list[str] | None = None) -> list[MetricDefinition]:
        """Fetch full metric definitions in a single SPARQL round-trip.

        One query returns every ``?p ?o`` triple for every matching metric subject,
        grouped by subject client-side. Pass ``names`` to fetch a specific subset;
        omit it to fetch every governed metric in the namespace.
        """
        if names == []:
            return []
        graph = _named_graph(namespace)
        prefix = _metric_uri(namespace, "")
        values_clause = ""
        if names:
            values = " ".join(_iri(_metric_uri(namespace, n)) for n in names)
            values_clause = f"VALUES ?s {{ {values} }}"

        query = f"""
        SELECT ?s ?p ?o WHERE {{
          GRAPH {_iri(graph)} {{
            {values_clause}
            FILTER(STRSTARTS(STR(?s), {_literal(prefix)}))
            ?s {_iri(RDF + "type")} {_iri(OWL + "Class")} .
            ?s {_iri(RDFS + "subClassOf")} {_iri(COA_VOCAB + "GovernedMetric")} .
            ?s ?p ?o .
          }}
        }}
        ORDER BY ?s
        """
        result = _sparql_query(query)
        bindings = result.get("results", {}).get("bindings", [])

        grouped: dict[str, list[dict[str, Any]]] = {}
        for binding in bindings:
            subject = binding["s"]["value"]
            grouped.setdefault(subject, []).append(binding)

        metrics: list[MetricDefinition] = []
        for uri, subject_bindings in grouped.items():
            name = uri.removeprefix(prefix)
            metrics.append(self._parse_metric(name, subject_bindings))
        return metrics

    def update_metric(self, namespace: str, name: str, metric: MetricDefinition) -> None:
        """Atomic delete + insert for a metric (full replacement)."""
        graph = _named_graph(namespace)
        uri = _metric_uri(namespace, name)
        triples = self._build_triples(namespace, metric)

        sparql = f"""
        WITH {_iri(graph)}
        DELETE {{ {_iri(uri)} ?p ?o }}
        INSERT {{
          {chr(10).join(triples)}
        }}
        WHERE {{ {_iri(uri)} ?p ?o }}
        """
        _sparql_update(sparql)
        logger.info("Metric updated", namespace=namespace, name=name)

    def delete_metric(self, namespace: str, name: str) -> bool:
        """Delete all triples for a metric. Returns True if metric existed."""
        graph = _named_graph(namespace)
        uri = _metric_uri(namespace, name)

        exists = self.get_metric(namespace, name) is not None
        if not exists:
            return False

        sparql = f"""
        WITH {_iri(graph)}
        DELETE {{ {_iri(uri)} ?p ?o }}
        WHERE {{ {_iri(uri)} ?p ?o }}
        """
        _sparql_update(sparql)
        logger.info("Metric deleted", namespace=namespace, name=name)
        return True

    def list_metric_names(
        self,
        namespace: str,
        limit: int = 1000,
        offset: int = 0,
        *,
        name: str | None = None,
        data_source_id: str | None = None,
        source_table: str | None = None,
    ) -> list[str]:
        """One page of legacy metric names, preserving the entire suffix of the namespace's metric URI."""
        graph = _named_graph(namespace)
        prefix = _metric_uri(namespace, "")
        filters: list[str] = []
        if name is not None:
            filters.append(f"VALUES ?s {{ {_iri(_metric_uri(namespace, name))} }}")
        if data_source_id:
            filters.append(f"?s {_iri(COA_VOCAB + 'dataSourceId')} {_literal(data_source_id)} .")
        if source_table:
            filters.append(f"?s {_iri(COA_VOCAB + 'sourceTable')} {_literal(source_table)} .")
        filter_clause = "\n    ".join(filters)

        query = f"""
        SELECT DISTINCT ?s WHERE {{
          GRAPH {_iri(graph)} {{
            ?s {_iri(RDF + "type")} {_iri(OWL + "Class")} .
            ?s {_iri(RDFS + "subClassOf")} {_iri(COA_VOCAB + "GovernedMetric")} .
            FILTER(STRSTARTS(STR(?s), {_literal(prefix)}))
            {filter_clause}
          }}
        }}
        ORDER BY ?s
        LIMIT {int(limit)}
        OFFSET {int(offset)}
        """
        rows = _sparql_query(query).get("results", {}).get("bindings", [])
        return [row["s"]["value"].removeprefix(prefix) for row in rows]

    def delete_metrics_named(self, namespace: str, names: list[str], batch: int = 200) -> int:
        """Delete the legacy metrics named, a VALUES batch per update; how many of them existed.

        Unlike delete_all_metrics_for_namespace, a metric created after ``names`` was listed is not touched.
        """
        graph = _named_graph(namespace)
        deleted = 0
        for start in range(0, len(names), batch):
            chunk = [n for n in names[start : start + batch] if is_storable_metric_name(n)]
            if not chunk:
                continue
            values = " ".join(_iri(_metric_uri(namespace, n)) for n in chunk)
            count_query = f"""
            SELECT (COUNT(DISTINCT ?s) AS ?count) WHERE {{
              GRAPH {_iri(graph)} {{ VALUES ?s {{ {values} }} ?s {_iri(RDF + "type")} {_iri(OWL + "Class")} . }}
            }}
            """
            bindings = _sparql_query(count_query).get("results", {}).get("bindings", [])
            deleted += int(bindings[0]["count"]["value"]) if bindings else 0
            _sparql_update(f"WITH {_iri(graph)} DELETE {{ ?s ?p ?o }} WHERE {{ VALUES ?s {{ {values} }} ?s ?p ?o . }}")
        return deleted

    def delete_all_metrics_for_namespace(self, namespace: str) -> int:
        """Delete ALL governed-metric triples from the namespace's metric graph.

        Authoritative, namespace-scoped deletion — does NOT depend on enumerating
        metric names from DynamoDB or calling get_metric() per metric. Idempotent:
        safe to call even if the graph is already empty or the namespace never had
        metrics.

        Returns: count of metric subjects deleted (0 if graph was already empty).
        """
        graph = _named_graph(namespace)

        count_query = f"""
        SELECT (COUNT(DISTINCT ?s) as ?count) WHERE {{
          GRAPH {_iri(graph)} {{
            ?s {_iri(RDF + "type")} {_iri(OWL + "Class")} .
            ?s {_iri(RDFS + "subClassOf")} {_iri(COA_VOCAB + "GovernedMetric")} .
          }}
        }}
        """
        result = _sparql_query(count_query)
        bindings = result.get("results", {}).get("bindings", [])
        count = int(bindings[0]["count"]["value"]) if bindings else 0

        if count == 0:
            logger.info("No metrics to delete", namespace=namespace)
            return 0

        delete_sparql = f"""
        WITH {_iri(graph)}
        DELETE {{ ?s ?p ?o }}
        WHERE {{
          ?s {_iri(RDF + "type")} {_iri(OWL + "Class")} .
          ?s {_iri(RDFS + "subClassOf")} {_iri(COA_VOCAB + "GovernedMetric")} .
          ?s ?p ?o .
        }}
        """
        _sparql_update(delete_sparql)
        logger.info("All metrics deleted", namespace=namespace, count=count)
        return count

    def drop_namespace_graph(self, namespace: str) -> None:
        """Drop the namespace's metric graphs, in one update.

        Its governed-metrics ontology graph (main's metrics and the projection) and its envelope graph (the governed
        objects, their revisions and the catalog revision).

        Only for the namespace deletion pipeline. Both graphs are the namespace's own, so no other namespace or
        shared graph is touched. Idempotent: SILENT, so an absent graph is not an error.
        """
        _sparql_update(
            f"DROP SILENT GRAPH {_iri(_named_graph(namespace))} ;\nDROP SILENT GRAPH {_iri(_envelope_graph(namespace))}"
        )
        logger.info("Namespace metric graph dropped", namespace=namespace)

    # ── Private helpers ─────────────────────────────────────────────────

    def _build_triples(self, namespace: str, metric: MetricDefinition) -> list[str]:
        """Build the RDF triples for a metric definition."""
        uri = _metric_uri(namespace, metric.name)
        triples = [
            f"{_iri(uri)} {_iri(RDF + 'type')} {_iri(OWL + 'Class')} .",
            f"{_iri(uri)} {_iri(RDFS + 'subClassOf')} {_iri(COA_VOCAB + 'GovernedMetric')} .",
            f"{_iri(uri)} {_iri(RDFS + 'label')} {_literal(metric.name)} .",
            f"{_iri(uri)} {_iri(RDFS + 'comment')} {_literal(metric.description)} .",
            f"{_iri(uri)} {_iri(COA_VOCAB + 'dataSourceId')} {_literal(metric.data_source_id)} .",
            f"{_iri(uri)} {_iri(COA_VOCAB + 'sourceTable')} {_literal(metric.source_table)} .",
        ]
        if metric.label:
            # Untagged plain literal: metric-service does not know the namespace
            # language, and readers take the label only from the untagged literal.
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'displayLabel')} {_literal(metric.label)} .")

        dialects_json = json.dumps(
            [{"dialect": d.dialect, "expression": d.expression} for d in metric.expression_dialects]
        )
        triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'expressionDialects')} {_literal(dialects_json)} .")

        if metric.default_time_grain:
            triples.append(
                f"{_iri(uri)} {_iri(COA_VOCAB + 'defaultTimeGrain')} {_literal(metric.default_time_grain)} ."
            )
        if metric.unit:
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'unit')} {_literal(metric.unit)} .")
        if metric.return_type:
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'returnType')} {_literal(metric.return_type)} .")
        if metric.defined_by:
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'definedBy')} {_literal(metric.defined_by)} .")
        if metric.effective_from:
            effective_literal = f"{_literal(metric.effective_from)}^^{_iri(XSD + 'date')}"
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'effectiveFrom')} {effective_literal} .")

        if metric.ai_context:
            ai_json = json.dumps(
                {
                    "synonyms": metric.ai_context.synonyms,
                    "instructions": metric.ai_context.instructions,
                    "examples": metric.ai_context.examples,
                }
            )
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'aiContext')} {_literal(ai_json)} .")

        # Fragment spec (parameters/presets/dimensions/measures) — one JSON literal
        if metric.fragment:
            triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'fragmentSpec')} {_literal(metric.fragment.to_json())} .")

        # Object property edges to referenced OWL classes (IRI → IRI)
        for class_uri in metric.ontology_concepts:
            if class_uri and class_uri.startswith(IRI_PREFIXES):
                triples.append(f"{_iri(uri)} {_iri(COA_VOCAB + 'governedMetricFor')} {_iri(class_uri)} .")

        return triples

    def _parse_metric(self, name: str, bindings: list[dict[str, Any]]) -> MetricDefinition:
        """Parse SPARQL SELECT bindings into a MetricDefinition."""
        props: dict[str, Any] = {}
        governed_for: list[str] = []

        for binding in bindings:
            p = binding["p"]["value"]
            o_val = binding["o"]["value"]

            if p == COA_VOCAB + "governedMetricFor":
                # Object property — value is an IRI
                governed_for.append(o_val)
            elif p == COA_VOCAB + "displayLabel":
                # Only the untagged literal is the label; a language-tagged one
                # (e.g. a later translation) must never be returned as it.
                if binding["o"].get("type", "literal") == "literal" and "xml:lang" not in binding["o"]:
                    props["label"] = o_val
            elif p in _LITERAL_METRIC_PROPERTIES:
                props[_LITERAL_METRIC_PROPERTIES[p]] = o_val
            else:
                _parse_structured_property(p, o_val, props)

        return MetricDefinition(
            name=name,
            description=props.get("description", ""),
            expression_dialects=props.get("expression_dialects", []),
            data_source_id=props.get("data_source_id", ""),
            source_table=props.get("source_table", ""),
            default_time_grain=props.get("default_time_grain"),
            unit=props.get("unit"),
            return_type=props.get("return_type"),
            ai_context=props.get("ai_context"),
            ontology_concepts=governed_for,
            defined_by=props.get("defined_by"),
            effective_from=props.get("effective_from"),
            fragment=props.get("fragment"),
            label=props.get("label"),
        )

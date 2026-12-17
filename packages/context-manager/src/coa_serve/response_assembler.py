# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unified response builder — every tier converges here."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog
from pyparsing import ParseException
from rdflib.plugins.sparql import prepareQuery

from .graph_context import (
    LEGACY_SUPPORTING_STATEMENTS_KEY,
    SUPPORTING_STATEMENTS_KEY,
    bound_supporting_statements,
    encode_supporting_statements,
    fair_bound_statement_groups,
)
from .models import ConfidenceScore, QueryResult
from .step_ids import StepId
from .tier1.matcher import DETERMINISTIC_MATCHERS
from .trace import TraceCollector

logger = structlog.get_logger(__name__)

# Wire bounds on an assembled graph context. The statement bounds in
# ``graph_context`` cap how much text ONE entity carries; these cap how many
# entities and edges a single response can carry at all. Without them the list
# length is whatever the retrieval loop accumulated, which is unbounded on the
# wire, in the session envelope, and in the client's renderer.
MAX_GRAPH_CONTEXT_ENTITIES = 200
MAX_GRAPH_CONTEXT_RELATIONSHIPS = 500

# Empty-result penalty factor for Tier-2 calibration: a conservative, untuned
# default.
_TIER2_EMPTY_RESULT_PENALTY = 0.5

ENGINE_LABEL = "COA EvaluateMetrics"
# EvaluateMetricsOutput members that qualify what the numbers mean; passed through unchanged.
_ENGINE_QUALIFIERS = ("overlap", "grain", "resolvedRange", "remoteCancellation")


def query_language(query: str) -> str:
    """``SPARQL`` when the compiled query parses as SPARQL 1.1, ``SQL`` when it does not parse, else ``unknown``.

    rdflib raises a plain ``Exception`` for SPARQL it parses but cannot prepare (an undeclared prefix); that is not
    evidence either way, and it must not fail the answer.
    """
    try:
        prepareQuery(query)
    except ParseException:
        return "SQL"
    except Exception:  # noqa: BLE001  rdflib's own error for a query it parsed but cannot prepare
        return "unknown"
    return "SPARQL"


def _metric_name(call: Mapping[str, Any]) -> str:
    metrics = call.get("metrics")
    return str(metrics[0]) if isinstance(metrics, list) and len(metrics) == 1 else "value"


def _group_field(call: Mapping[str, Any]) -> str:
    """The grouped dimension's name: the reply carries none for groups, so it is the call's one groupBy field."""
    group_by = call.get("groupBy")
    first = group_by[0] if isinstance(group_by, list) and group_by else None
    return str(first.get("field")) if isinstance(first, dict) and first.get("field") else "group"


def _cells(metric: str, value: Any) -> dict[str, Any]:
    """A value's cells: one for a number, one per part for an average's ``{avg, sum, count}``."""
    if isinstance(value, dict):
        return {f"{metric}.{part}": v for part, v in value.items()}
    return {metric: value}


def _split_averages(row: dict[str, Any], averages: set[str]) -> dict[str, Any]:
    """Each average-typed cell split into its parts as ``_cells`` does, unless a part would replace another column."""
    out: dict[str, Any] = {}
    for name, value in row.items():
        parts = _cells(name, value) if name in averages and isinstance(value, dict) else {name: value}
        out |= parts if not (set(parts) - {name}) & set(row) else {name: value}
    return out


def evaluated_rows(
    call: Mapping[str, Any], answer: Mapping[str, Any], *, graph_aggregate: bool = False
) -> list[dict[str, Any]] | None:
    """The answer as rows: the route's own columns and rows when it sends them, else its groups, value or members.

    For a graph Tier 1 aggregate, a column the route types ``average`` splits into ``.avg``, ``.sum``, ``.count``.
    """
    columns, rows = answer.get("columns"), answer.get("rows")
    if isinstance(columns, list) and isinstance(rows, list):
        names = [str(c.get("name")) for c in columns if isinstance(c, dict)]
        table = [dict(zip(names, row, strict=False)) for row in rows if isinstance(row, list)]
        if not graph_aggregate:
            return table
        averages = {str(c.get("name")) for c in columns if isinstance(c, dict) and c.get("datatype") == "average"}
        return [_split_averages(row, averages) for row in table]
    metric = _metric_name(call)
    if isinstance(answer.get("groups"), list):
        field = _group_field(call)
        groups = [g for g in answer["groups"] if isinstance(g, dict)]
        return [{field: g.get("key"), **_cells(metric, g.get("value"))} for g in groups]
    if "value" in answer:
        return [_cells(metric, answer["value"])]
    if isinstance(answer.get("members"), list):
        return [{"member": m} for m in answer["members"]]
    return None


def _evaluated_summary(
    call: Mapping[str, Any], answer: Mapping[str, Any], rows: list[dict[str, Any]] | None, graph_aggregate: bool
) -> str:
    executions = answer.get("answerExecutions")
    if answer.get("status") != "ok":
        return f"{ENGINE_LABEL} refused this request: `{answer.get('code')}` ({executions} executions)."
    metric = _metric_name(call)
    if isinstance(answer.get("groups"), list):
        overlap = " Groups overlap: their counts may not add up to the total." if answer.get("overlap") else ""
        return f"{metric} by {_group_field(call)}: {len(answer['groups'])} groups.{overlap}"
    value = answer.get("value")
    if graph_aggregate and isinstance(value, dict) and value.get("avg") is not None:
        return f"{metric}: {value['avg']}"  # a graph Tier 1 average
    if "value" in answer and not isinstance(value, dict):
        return f"{metric}: {value}"
    return f"{len(rows or [])} rows."


def _named(text: object) -> str:
    """A stored name shown in the answer: a Markdown code span, so data never renders as a link, image or markup."""
    return "`" + str(text).replace("`", "'").replace("\n", " ") + "`"


def _source_match_not_found(finding: dict) -> str:
    """What is true of a name the exact lookup did not find when the search was not complete.

    Only a search without the catalog may say other spellings were not searched; with the catalog searched, the
    search was incomplete because other entities hold the name, more than could be read.
    """
    name = _named(finding.get("name"))
    held = "other entities hold that name, more than could be read"
    if finding.get("catalogSearched") is False:
        text = f"{name} is not stored exactly as written; other spellings of it were not searched"
        return text + (f", and {held}." if finding.get("otherHoldersCutShort") else ".")
    if finding.get("otherHoldersCutShort"):
        return f"No label equal to {name} was found on the property the query tests, nor a close spelling; {held}."
    return f"No label equal to {name} was found on the property the query tests; the search was not complete."


def _names_answer(findings: list[dict], unchecked: int = 0) -> tuple[str, bool] | None:
    """(the answer when the query found nothing because of its names, whether that is certainly the reason).

    ``None`` when every name is stored and matched (the empty answer is then a real 0). Certain when no name the
    query tests is both stored and matched, and every name it tests was checked (``unchecked`` counts those that
    were not: a name left unchecked may be the one that exists): then nothing it asks about exists as written.

    A name whose search was not complete (status "source_match_not_found") is never said to be absent, and the
    answer is then never certain; what is said depends on why the search was not complete (see
    :func:`_source_match_not_found`).
    """
    inexact = [f for f in findings if f.get("status") == "source_match_not_found"]
    missing = [f for f in findings if not f.get("found") and f not in inexact]
    unmatched = [f for f in findings if f.get("found") and not f.get("matched")]
    if not (missing or unmatched or inexact):
        return None
    parts = [_source_match_not_found(f) for f in inexact]
    for f in missing:
        closest = ", ".join(_named(s) for s in f.get("stored") or [])
        parts.append(
            f"No stored name matches {_named(f.get('name'))}" + (f" (closest: {closest})" if closest else "") + "."
        )
    for f in unmatched:
        stored = ", ".join(_named(s) for s in f.get("stored") or [])
        parts.append(
            f"{_named(f.get('name'))} is stored"
            + (f" as {stored}" if stored else " in another form")
            + ", which the query's test does not match."
        )
    certain = len(missing) + len(unmatched) == len(findings) and unchecked == 0
    tail = (
        "So the query found nothing: this is not a count of 0 for something that exists."
        if certain
        else "This may be why the query found nothing."
    )
    return " ".join(parts) + " " + tail, certain


def _first_non_empty_string(*values: object) -> str | None:
    """Return the first non-blank string from ``values``."""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return None


@dataclass(frozen=True)
class GraphContextDrops:
    """Counts of graph evidence discarded while mapping to the wire shape.

    Every count here is evidence the caller supplied and the response does NOT
    contain, so each one has to reach the trace and ``degradedSources``: an empty
    ``relationships`` list must never be ambiguous between "the graph had no edges"
    and "every edge was thrown away".
    """

    relationships_without_identity: int = 0
    entities_without_uri: int = 0
    entities_over_bound: int = 0
    relationships_over_bound: int = 0

    @property
    def total(self) -> int:
        """How many pieces of supplied graph evidence were discarded."""
        return (
            self.relationships_without_identity
            + self.entities_without_uri
            + self.entities_over_bound
            + self.relationships_over_bound
        )

    def describe(self) -> str:
        """Human-readable summary for a trace detail / degraded-source record."""
        parts = [
            f"{self.relationships_without_identity} relationship(s) with no predicate identity",
            f"{self.entities_without_uri} entities with no uri",
            f"{self.entities_over_bound} entities over the {MAX_GRAPH_CONTEXT_ENTITIES} bound",
            f"{self.relationships_over_bound} relationship(s) over the {MAX_GRAPH_CONTEXT_RELATIONSHIPS} bound",
        ]
        counts = (
            self.relationships_without_identity,
            self.entities_without_uri,
            self.entities_over_bound,
            self.relationships_over_bound,
        )
        return "dropped " + "; ".join(part for part, count in zip(parts, counts, strict=True) if count)


def _canonical_graph_context(
    graph_context: Sequence[dict], *, include_statements: bool = True
) -> tuple[dict, GraphContextDrops]:
    """Map internal GraphEntity dictionaries to the Smithy GraphContext shape.

    Returns the canonical context plus a count of everything discarded, so the
    caller can make the discards observable rather than returning a quietly
    thinned-out graph.

    ``include_statements=False`` leaves every entity's ``supportingStatements``
    out. Those statements are retrieved text (an edge-typed traversal's
    statement, or lexical text with no source document) that used to travel as
    ``supportingContent`` items, so a caller who opted out of supporting content
    must not receive them through ``graphContext`` instead.
    """
    entities: list[dict] = []
    entity_statements: list[list[str]] = []
    relationships: list[dict] = []
    seen_relationships: set[tuple[str, str, str]] = set()
    entities_without_uri = 0
    relationships_without_identity = 0

    for raw_entity in graph_context:
        uri = _first_non_empty_string(raw_entity.get("uri"))
        if uri is None:
            entities_without_uri += 1
            continue

        entity: dict = {
            "uri": uri,
            "label": _first_non_empty_string(raw_entity.get("label")) or uri,
        }
        entity_type = _first_non_empty_string(raw_entity.get("type"))
        if entity_type is not None:
            entity["type"] = entity_type
        properties = raw_entity.get("properties")
        if isinstance(properties, dict) and properties:
            canonical_properties = {
                str(key): str(value)
                for key, value in properties.items()
                if key not in {SUPPORTING_STATEMENTS_KEY, LEGACY_SUPPORTING_STATEMENTS_KEY}
            }
            if canonical_properties:
                entity["properties"] = canonical_properties
            entity_statements.append(
                bound_supporting_statements(
                    properties.get(
                        SUPPORTING_STATEMENTS_KEY,
                        properties.get(LEGACY_SUPPORTING_STATEMENTS_KEY),
                    )
                )
                if include_statements
                else []
            )
        else:
            entity_statements.append([])
        entities.append(entity)

        raw_relationships = raw_entity.get("relationships")
        if not isinstance(raw_relationships, list | tuple):
            continue
        for raw_relationship in raw_relationships:
            if not isinstance(raw_relationship, dict):
                continue
            source_uri = _first_non_empty_string(
                raw_relationship.get("sourceUri"),
                raw_relationship.get("source_uri"),
            )
            predicate_uri = _first_non_empty_string(
                raw_relationship.get("predicateUri"),
                raw_relationship.get("predicate_uri"),
            )
            target_uri = _first_non_empty_string(
                raw_relationship.get("targetUri"),
                raw_relationship.get("target_uri"),
            )
            if source_uri is None or predicate_uri is None or target_uri is None:
                # A relationship with no stable predicate identity cannot be put on
                # the wire (``predicateUri`` is @required and a human-readable label
                # is not an identifier). Producers reading a label-only property
                # graph mint a synthetic tenant-scoped IRI upstream
                # (``graph_tool.synthetic_predicate_uri``); anything still arriving
                # without one is genuinely unidentifiable, so it is counted here and
                # reported by the caller.
                relationships_without_identity += 1
                continue
            relationship_key = (source_uri, predicate_uri, target_uri)
            if relationship_key in seen_relationships:
                continue
            seen_relationships.add(relationship_key)
            relationship = {
                "sourceUri": source_uri,
                "predicateUri": predicate_uri,
                "targetUri": target_uri,
            }
            predicate_label = _first_non_empty_string(
                raw_relationship.get("predicateLabel"),
                raw_relationship.get("predicate_label"),
            )
            if predicate_label is not None:
                relationship["predicateLabel"] = predicate_label
            relationships.append(relationship)

    entities_over_bound = max(0, len(entities) - MAX_GRAPH_CONTEXT_ENTITIES)
    relationships_over_bound = max(0, len(relationships) - MAX_GRAPH_CONTEXT_RELATIONSHIPS)
    del entities[MAX_GRAPH_CONTEXT_ENTITIES:]
    del entity_statements[MAX_GRAPH_CONTEXT_ENTITIES:]
    del relationships[MAX_GRAPH_CONTEXT_RELATIONSHIPS:]

    for entity, statements in zip(entities, fair_bound_statement_groups(entity_statements), strict=True):
        if not statements:
            continue
        properties = entity.setdefault("properties", {})
        properties[SUPPORTING_STATEMENTS_KEY] = encode_supporting_statements(statements)

    return {"entities": entities, "relationships": relationships}, GraphContextDrops(
        relationships_without_identity=relationships_without_identity,
        entities_without_uri=entities_without_uri,
        entities_over_bound=entities_over_bound,
        relationships_over_bound=relationships_over_bound,
    )


class ResponseAssembler:
    """Builds QueryResult from tier-specific resolution outputs."""

    def __init__(self, model_id: str = "unknown") -> None:
        """Store the default model id stamped into assembled response metadata.

        Args:
            model_id: Default LLM model id recorded in response metadata when a
                per-call override is not supplied.
        """
        self._model_id = model_id

    def base_metadata(self, namespace: str, principal: str | None = None, model_id: str | None = None) -> dict:
        """Common metadata fields shared across all tiers."""
        meta: dict = {
            "namespace": namespace,
            "modelId": model_id or self._model_id,
        }
        if principal:
            meta["principal"] = principal
        return meta

    def assemble_nl_to_sql(
        self,
        *,
        rows: list[dict],
        columns: list[str],
        sql_used: str,
        confidence: float,
        retrieved_tables: list[str],
        expanded_tables: list[str],
        trace: TraceCollector,
        namespace: str,
        principal: str | None = None,
        strategy: str | None = None,
        model_id: str | None = None,
        ontology_version: str | None = None,
        include_sql: bool = False,
    ) -> QueryResult:
        """Build a Tier-2 QueryResult from an NL-to-SQL resolution.

        Args:
            rows: Result rows returned by the executed SQL.
            columns: Column names of the result set.
            sql_used: The SQL statement that was executed.
            confidence: Resolution confidence score in [0, 1].
            retrieved_tables: Tables surfaced by ontology retrieval.
            expanded_tables: Tables added via schema expansion.
            trace: Processing-trace collector for this request.
            namespace: Namespace the query ran against.
            principal: Optional authenticated caller identity.
            strategy: Optional Tier-2 strategy label recorded in metadata.
            model_id: Optional per-call model id override.
            ontology_version: Version of the ontology the query ran against,
                when the caller can name one.
            include_sql: When False (default), the generated SQL is withheld from
                ``query_used`` — it exposes internal source schema (table + column
                names, joins). Gated on caller opt-in AND ``viewSource``.

        Returns:
            A QueryResult tagged as Tier 2.
        """
        metadata = self.base_metadata(namespace, principal, model_id=model_id)
        metadata["columns"] = columns
        metadata["retrieved_tables"] = retrieved_tables
        metadata["expanded_tables"] = expanded_tables
        if strategy:
            metadata["strategy"] = strategy
        return QueryResult(
            tier=2,
            confidence=ConfidenceScore(score=confidence, rationale="LLM-generated SQL from ontology retrieval"),
            result_rows=rows,
            query_used=sql_used if include_sql else None,
            trace=trace.steps,
            ontology_version=ontology_version,
            metadata=metadata,
        ).with_raw_artifacts(query_used=sql_used)

    def assemble_tier2_not_answerable(
        self,
        *,
        reason: str,
        trace: TraceCollector,
        namespace: str,
        kind: str | None = None,
        principal: str | None = None,
        strategy: str | None = None,
        model_id: str | None = None,
        ontology_version: str | None = None,
    ) -> QueryResult:
        """Build a Tier-2 QueryResult for a refusal: the structured data cannot answer.

        A structured strategy reported, through a ``NOT_ANSWERABLE_<kind>`` sentinel row,
        that no table can answer the question (a period the tables do not cover, or a
        measure no column holds). That is a refusal, not data, so it is returned as a
        plain synthesized answer carrying only ``reason`` (the writer's explanation, with
        the sentinel prefix already stripped), with no result rows and zero confidence —
        never as a one-row table showing the raw sentinel at the writer's own confidence.

        Args:
            reason: The plain-text explanation, sentinel prefix removed.
            kind: The refusal kind (``range`` or ``field``), which picks the sentence
                the reason is put in.
            trace: Processing-trace collector for this request.
            namespace: Namespace the query ran against.
            principal: Optional authenticated caller identity.
            strategy: Optional Tier-2 strategy label recorded in metadata.
            model_id: Optional per-call model id override.
            ontology_version: Ontology version, when the caller can name one.

        Returns:
            A QueryResult tagged as Tier 2 with a prose refusal and zero confidence.
        """
        metadata = self.base_metadata(namespace, principal, model_id=model_id)
        if strategy:
            metadata["strategy"] = strategy
        # Marks the answer as a final Tier 2 refusal, so no later attempt replaces it.
        metadata["tier2Refusal"] = True
        return QueryResult(
            tier=2,
            confidence=ConfidenceScore(score=0.0, rationale="Structured data cannot answer this question"),
            synthesized_answer=refusal_sentence(reason, kind),
            trace=trace.steps,
            ontology_version=ontology_version,
            metadata=metadata,
        )

    def assemble_tier1(
        self,
        *,
        rows: list[dict],
        partial: bool = False,
        columns: list[str],
        metric_name: str,
        sql_used: str,
        trace: TraceCollector,
        namespace: str,
        principal: str | None = None,
        match_confidence: float = 1.0,
        match_source: str = "name",
        matched_by: str | None = None,
        stage: str | None = None,
        model_id: str | None = None,
        ontology_version: str | None = None,
        include_sql: bool = False,
        query_language: str = "sql",
        include_sparql: bool = False,
    ) -> QueryResult:
        """Build a Tier-1 QueryResult from a pre-defined metric resolution.

        Args:
            rows: Result rows from the metric's SQL.
            partial: Whether additional matching members exist beyond the requested page.
            columns: Column names of the result set.
            metric_name: Name of the resolved metric.
            sql_used: The SQL statement that was executed.
            trace: Processing-trace collector for this request.
            namespace: Namespace the metric ran against.
            principal: Optional authenticated caller identity.
            match_confidence: Matcher similarity ratio (used for fuzzy matches).
            match_source: How the metric was matched (``name``, ``fuzzy`` or ``fragment``).
            matched_by: The fragment matcher mode that matched it (``spacy``, ``llm``), kept in the
                metadata as ``matchedBy``.
            stage: A model-read match's stage as a reader sees it ("LLM matcher"); it opens the
                rationale.
            model_id: Optional per-call model id override.
            ontology_version: Version of the ontology the query ran against,
                when the caller can name one.
            query_language: ``"sparql"`` when ``sql_used`` is a SPARQL metric's query (see ``include_sparql``).
            include_sparql: Opt-in AND viewOntology: whether a SPARQL metric's query is shown.
            include_sql: When False (default), the executed metric SQL is withheld
                from ``query_used`` — it exposes internal source schema (table +
                column names). Gated on caller opt-in AND the ``viewSource`` right.

        Returns:
            A QueryResult tagged as Tier 1; confidence is 1.0 for exact matches
            and the similarity ratio for fuzzy near-matches.
        """
        # an EXACT name/synonym match is deterministic (confidence 1.0);
        # a FUZZY near-miss carries the matcher's similarity ratio (< 1.0) so the
        # response honestly signals it was an approximate resolution.
        if match_source == "fuzzy":
            rationale = f"Fuzzy metric near-match: {metric_name} (similarity {match_confidence:.2f})"
            score = min(1.0, max(0.0, match_confidence))
        elif match_source == "fragment" and matched_by is not None and matched_by not in DETERMINISTIC_MATCHERS:
            # A model-read fragment match passed the deterministic grounding and validation, but a model
            # read the question: it is never labelled deterministic.
            # The score stays the matcher line's (it scores a fragment answer 1.0); the label is the honesty.
            label = stage or matched_by
            rationale = f"{label}, grounded and validated: {metric_name}"
            score = min(1.0, max(0.0, match_confidence))
        else:
            rationale = f"Deterministic metric: {metric_name}"
            score = 1.0
        metadata = self.base_metadata(namespace, principal, model_id=model_id)
        metadata["columns"] = columns
        if matched_by:
            metadata["matchedBy"] = matched_by
        if query_language == "sparql":
            # A SPARQL metric's query is a schema artifact of the graph: shown only with ``include_sparql``.
            metadata["queryLanguage"] = query_language
            return QueryResult(
                tier=1,
                confidence=ConfidenceScore(score=score, rationale=rationale),
                result_rows=rows,
                partial=partial,
                sparql_generated=sql_used if include_sparql else None,
                trace=trace.steps,
                ontology_version=ontology_version,
                metadata=metadata,
            ).with_raw_artifacts(query_used=None, sparql=sql_used)
        return QueryResult(
            tier=1,
            confidence=ConfidenceScore(score=score, rationale=rationale),
            result_rows=rows,
            partial=partial,
            query_used=sql_used if include_sql else None,
            trace=trace.steps,
            ontology_version=ontology_version,
            metadata=metadata,
        ).with_raw_artifacts(query_used=sql_used)

    @staticmethod
    def _calibrate_tier2(
        base_confidence: float,
        row_count: int | None,
        truncated: bool,
        withheld_count: int = 0,
    ) -> ConfidenceScore:
        """multi-factor Tier-2 confidence from in-hand signals.

        Starts from the LLM self-rating (base_confidence) and applies, using
        ONLY signals the orchestrator already holds at assembly time:
        - empty-result penalty when the executed SQL returned zero rows;
        - a truncation annotation when results were capped.
        Returns a ConfidenceScore whose rationale enumerates the applied factors.

        row_count contract: ``None`` means UNKNOWN (no penalty — never guess);
        ``0`` is the caller's assertion of a CONFIRMED empty result (penalty).
        The production caller passes the executor QueryResult's required
        ``row_count``, where 0 is always a real executed-and-empty result.

        withheld_count: rows removed AFTER execution by strict-mode SHACL
        blocking. When it is >0 a zero ``row_count`` is a POLICY SUPPRESSION,
        not an executed-empty result, so the empty-result penalty must NOT
        apply (the query DID find rows; policy withheld them) — otherwise a
        suppression is mislabeled as "the query found nothing".
        """
        factors: list[str] = ["NL-to-SPARQL translation"]
        score = base_confidence

        # Empty-result penalty: zero rows is weak evidence the translation
        # actually answered the question, so lower confidence. But rows removed
        # by strict-mode blocking (withheld_count>0) are NOT an executed-empty
        # result — the query found rows; rules suppressed them.
        if row_count == 0 and withheld_count > 0:
            factors.append(f"{withheld_count} row(s) withheld by rules")
        elif row_count == 0:
            score *= _TIER2_EMPTY_RESULT_PENALTY
            factors.append("empty result (0 rows) penalty")

        # Truncation: annotate only — truncated results are still valid evidence,
        # so this does not change the score, just records the caveat.
        if truncated:
            factors.append("results truncated")

        score = min(1.0, max(0.0, score))
        return ConfidenceScore(score=score, rationale="; ".join(factors))

    def assemble_tier2(
        self,
        *,
        rows: list[dict] | None,
        columns: list[str] | None,
        sql_used: str | None,
        sparql: str,
        confidence: float,
        ontology_version: str | None,
        data_sources: list[str] | None,
        trace: TraceCollector,
        namespace: str,
        principal: str | None = None,
        row_count: int | None = None,
        truncated: bool = False,
        strategy: str | None = None,
        model_id: str | None = None,
        include_sql: bool = False,
        include_sparql: bool = False,
        withheld_count: int = 0,
        name_findings: list[dict] | None = None,
        empty_answer: bool = False,
        names_unchecked: int = 0,
    ) -> QueryResult:
        """Build a Tier-2 QueryResult from a VKG (NL-to-SPARQL) resolution.

        Applies multi-factor Tier-2 confidence calibration (empty-result penalty,
        truncation annotation) before assembly.

        Args:
            rows: Result rows from the executed SQL, or None if unknown.
            columns: Column names of the result set, if available.
            sql_used: The SQL compiled from SPARQL, if available.
            sparql: The generated SPARQL query.
            confidence: Base (LLM self-rated) confidence in [0, 1].
            ontology_version: Ontology version used for translation.
            data_sources: Data sources referenced by the query.
            trace: Processing-trace collector for this request.
            namespace: Namespace the query ran against.
            principal: Optional authenticated caller identity.
            row_count: Confirmed row count; ``None`` means unknown (no penalty).
            truncated: Whether the result set was capped.
            strategy: Optional Tier-2 strategy label recorded in metadata.
            model_id: Optional per-call model id override.
            include_sql: When False (default), the compiled SQL is withheld from
                ``query_used`` — it exposes source table/column names. Gated on
                caller opt-in AND ``viewSource``.
            include_sparql: When False (default), the generated SPARQL is withheld
                from ``sparql_generated`` — it exposes ontology class/property
                names. Gated on caller opt-in AND ``viewOntology``.
            withheld_count: Rows removed after execution by strict-mode SHACL
                blocking; when >0 a zero ``row_count`` is a policy suppression,
                not an executed-empty result (no empty-result penalty).
            name_findings: What each name the query compares with a label stands for in the data
                (``stored_labels.NameFinding``), carried in ``metadata["names"]``. The property and
                entity IRIs are schema terms: shown only with ``include_sparql``.
            empty_answer: The query found nothing (no rows, or only zero aggregates; the strategy reads
                it off the query). With a name not stored, or stored in a form the query's test does not
                match, the answer says so rather than a bare 0.
            names_unchecked: How many of the names the query tests have no finding (see ``NameChecks``): with any,
                the answer does not state the names as the certain reason for the empty result.

        Returns:
            A QueryResult tagged as Tier 2 with calibrated confidence.
        """
        metadata = self.base_metadata(namespace, principal, model_id=model_id)
        if columns:
            metadata["columns"] = columns
        if strategy:
            metadata["strategy"] = strategy

        # When row_count is not supplied but rows are materialized, derive it so a
        # visible empty result still triggers the calibration penalty.
        # rows=None remains "unknown" → no penalty.
        if row_count is None and rows is not None:
            row_count = len(rows)

        findings = list(name_findings or [])
        if findings:
            metadata["names"] = [
                f if include_sparql else {k: v for k, v in f.items() if k not in ("property", "iris")} for f in findings
            ]
        explained = _names_answer(findings, names_unchecked) if empty_answer else None
        calibrated = self._calibrate_tier2(confidence, row_count, truncated, withheld_count)
        if explained and explained[1] and row_count != 0:
            # A zero count that only exists because the name is not stored: penalised as an empty result
            # would be (zero rows already are, in _calibrate_tier2).
            calibrated = ConfidenceScore(
                score=calibrated.score * _TIER2_EMPTY_RESULT_PENALTY,
                rationale=f"{calibrated.rationale}; the name asked about is not in the data",
            )

        return QueryResult(
            tier=2,
            confidence=calibrated,
            synthesized_answer=explained[0] if explained else None,
            result_rows=rows,
            query_used=sql_used if include_sql else None,
            sparql_generated=sparql if include_sparql else None,
            trace=trace.steps,
            ontology_version=ontology_version,
            data_sources=data_sources,
            metadata=metadata,
        ).with_raw_artifacts(query_used=sql_used, sparql=sparql)

    def assemble_tier3(
        self,
        *,
        synthesized_answer: str,
        supporting_content: Sequence[dict] | None,
        graph_context: Sequence[dict],
        confidence: float,
        guardrail_blocked: bool = False,
        trace: TraceCollector,
        namespace: str,
        principal: str | None = None,
        degraded_sources: Sequence[dict] | None = None,
        model_id: str | None = None,
        partial: bool = False,
        ontology_version: str | None = None,
        execution_mode: str | None = None,
        query_used: str | None = None,
        sparql_generated: str | None = None,
        include_sql: bool = False,
        include_sparql: bool = False,
    ) -> QueryResult:
        """Build a Tier-3 QueryResult from an agentic synthesis.

        Args:
            synthesized_answer: The natural-language answer produced by synthesis.
            supporting_content: Retrieved chunks backing the answer. ``None`` when the
                caller opted out (``includeSupporting=False``) — the field is then
                omitted from the response, as on Tier 1/2; ``[]`` means none found.
            graph_context: Graph entities used as context. Their
                ``supportingStatements`` are omitted when ``supporting_content``
                is ``None``; entities and relationships are always returned.
            confidence: Resolution confidence in [0, 1]; forced to 0 when blocked.
            guardrail_blocked: Whether a guardrail blocked the synthesized answer.
            trace: Processing-trace collector for this request.
            namespace: Namespace the query ran against.
            principal: Optional authenticated caller identity.
            degraded_sources: Retrieval sources that errored/timed out; presence
                marks the result as ``partial``.
            model_id: Optional per-call model id override.
            partial: Whether the result is incomplete (e.g. a budget/timeout cut
                the reasoning loop short); surfaced on the QueryResult.
            ontology_version: Version of the ontology the query ran against,
                when the caller can name one.
            execution_mode: The resolved execution mode ("standard" /
                "deep-reasoning"), so the console labels an answer by its mode.
                ``None`` leaves the field unset.
            query_used: SQL the agentic loop built + executed.
            sparql_generated: SPARQL the agentic loop built + executed.
            include_sql: When False (default), ``query_used`` is WITHHELD — it
                exposes source table/column schema. Gated on caller opt-in AND
                ``viewSource``.
            include_sparql: When False (default), ``sparql_generated`` is WITHHELD
                — it exposes ontology schema. Gated on caller opt-in AND
                ``viewOntology``.

        Returns:
            A QueryResult tagged as Tier 3.
        """
        # Defense-in-depth clamp: a guardrail block forces confidence 0 (it can
        # only lower the score).
        if guardrail_blocked:
            confidence = 0.0
        metadata = self.base_metadata(namespace, principal, model_id=model_id)

        # ``None`` is the opt-out (see Args). Graph statement text is retrieved
        # text too, so it goes with the opt-out rather than moving to ``graphContext``.
        canonical_graph_context, drops = _canonical_graph_context(
            graph_context, include_statements=supporting_content is not None
        )
        all_degraded_sources = list(degraded_sources or ())
        if drops.total:
            # Without this, "the graph returned no edges" and "every edge was
            # discarded" are the same empty list to an operator: no trace step, no
            # degraded source, no log. The synthesizer may already have asserted the
            # discarded relationship in the answer text.
            detail = drops.describe()
            logger.warning(
                "graph_context_evidence_dropped",
                namespace=namespace,
                relationships_without_identity=drops.relationships_without_identity,
                entities_without_uri=drops.entities_without_uri,
                entities_over_bound=drops.entities_over_bound,
                relationships_over_bound=drops.relationships_over_bound,
                retained_entities=len(canonical_graph_context["entities"]),
                retained_relationships=len(canonical_graph_context["relationships"]),
            )
            trace.record(StepId.RESPONSE_ASSEMBLE, "degraded", 0, detail=detail)
            all_degraded_sources.append(
                {
                    "source": str(StepId.RESPONSE_ASSEMBLE),
                    "reason": "graph_context_evidence_dropped",
                    "detail": detail,
                }
            )

        if all_degraded_sources:
            metadata["degradedSources"] = all_degraded_sources
        return QueryResult(
            tier=3,
            confidence=ConfidenceScore(score=confidence, rationale="Agentic synthesis"),
            synthesized_answer=synthesized_answer,
            supporting_content=None if supporting_content is None else list(supporting_content),
            graph_context=canonical_graph_context,
            guardrail_blocked=guardrail_blocked,
            query_used=query_used if include_sql else None,
            sparql_generated=sparql_generated if include_sparql else None,
            execution_mode=execution_mode,
            trace=trace.steps,
            # ``partial`` signals the answer was built from INCOMPLETE inputs: a
            # retrieval source errored/timed out, or graph evidence was discarded.
            partial=bool(all_degraded_sources) or partial,
            ontology_version=ontology_version,
            metadata=metadata,
        ).with_raw_artifacts(query_used=query_used, sparql=sparql_generated)

    def assemble_evaluated(
        self,
        *,
        namespace: str,
        call: Mapping[str, Any],
        answer: Mapping[str, Any],
        trace: TraceCollector,
        include_sql: bool = False,
        include_sparql: bool = False,
        route: str | None = None,
        graph_aggregate: bool = False,
        principal: str | None = None,
    ) -> QueryResult:
        """Build a Tier-1 QueryResult from an EvaluateMetrics reply (a structured request).

        Values, refusal codes and the qualifiers (overlap, grain, resolvedRange, remoteCancellation) are the
        engine's, passed through unchanged. The compiled query is withheld by its language: SQL unless
        ``include_sql`` (viewSource), SPARQL unless ``include_sparql`` (viewOntology).

        Args:
            namespace: Namespace the call ran against.
            call: The EvaluateMetrics call as sent.
            answer: The route's reply body.
            trace: Processing-trace collector for this request.
            include_sql: Opt-in AND viewSource: whether a compiled SQL query is shown.
            include_sparql: Opt-in AND viewOntology: whether a compiled SPARQL query is shown.
            route: The route that answered, recorded in metadata.
            graph_aggregate: Graph Tier 1 asked for an aggregate: its average answers with its avg.
            principal: Who the call ran as (the caller's own token), recorded in metadata.

        Returns:
            A QueryResult tagged as Tier 1.
        """
        ok = answer.get("status") == "ok"
        rows = evaluated_rows(call, answer, graph_aggregate=graph_aggregate) if ok else None
        query = answer.get("query") if ok and isinstance(answer.get("query"), str) else None
        language = query_language(query) if query else None
        metadata = self.base_metadata(namespace, principal, model_id="none")
        metadata |= {
            "engine": ENGINE_LABEL,
            "engineStatus": answer.get("status"),
            "answerExecutions": answer.get("answerExecutions"),
            "structuredRequest": "sample prompt",
        }
        metadata |= {k: answer[k] for k in _ENGINE_QUALIFIERS if k in answer}
        if route:
            metadata["route"] = route
        if language:
            metadata["queryLanguage"] = language
        if not ok:
            metadata["refusal"] = answer.get("code")
            if answer.get("message"):
                # The route's own message to this caller, capped as the trace caps it.
                metadata["refusalMessage"] = str(answer["message"])[:500]
        rationale = f"Deterministic: {ENGINE_LABEL}" if ok else f"Refused by {ENGINE_LABEL}: {answer.get('code')}"
        return QueryResult(
            tier=1,
            confidence=ConfidenceScore(score=1.0 if ok else 0.0, rationale=rationale),
            result_rows=rows,
            synthesized_answer=_evaluated_summary(call, answer, rows, graph_aggregate),
            query_used=query if include_sql and language in ("SQL", "unknown") else None,
            sparql_generated=query if include_sparql and language == "SPARQL" else None,
            trace=trace.steps,
            metadata=metadata,
        ).with_raw_artifacts(
            query_used=query if language in ("SQL", "unknown") else None,
            sparql=query if language == "SPARQL" else None,
        )


def refusal_sentence(reason: str, kind: str | None) -> str:
    """The answer a Tier 2 refusal shows.

    A RANGE reason is already a sentence ("March 2031 is outside the data; …") and is
    shown as it is. A FIELD reason is a fragment ("no travel reimbursement policy field
    for expense") that reads as internal output on its own, so it follows a sentence
    saying the data has no such information.
    """
    reason = " ".join(reason.split())
    if kind == "range" and reason:
        return reason
    lead = "The data in this namespace has no information that answers this question."
    return f"{lead} ({reason.rstrip('.')})" if reason else lead

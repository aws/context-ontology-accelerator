// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Serve (Data Layer) — shapes and operations for runtime query, retrieval,
// and graph traversal. The service definition lives in data-layer.smithy.
$version: "2"

namespace com.amazon.semanticcontext.datalayer

use com.amazon.semanticcontext.common#AccessDeniedError
use com.amazon.semanticcontext.common#Uuid
use com.amazon.semanticcontext.common#ValidationError

// ══════════════════════════════════════════════════════════════════════════════
// Errors
// ══════════════════════════════════════════════════════════════════════════════
/// Returned with HTTP 404 when the target namespace does not exist or is not
/// visible to the caller.
@error("client")
@httpError(404)
structure NamespaceNotFoundError {
    /// Human-readable description of the error.
    @required
    message: String

    /// Identifier of the namespace that was not found.
    namespaceId: String

    /// Always `UNKNOWN_NAMESPACE` when set. Set on every operation that raises
    /// `NamespaceNotFoundError` (`Query`, `TranslateSPARQL`, `KBSearch`,
    /// `GraphTraverse`, `DescribeSchema`), not only `Query`. Typed as a
    /// single-value enum so a client knows no other value can appear here.
    rejectionCode: NamespaceRejectionCode
}

/// Why a well-formed request was rejected before any tier ran, as carried by
/// `QueryRejectedError`. A rejected request makes no LLM call.
///
/// Scoped to a request that already passed model validation. Malformed input —
/// a blank `query`, a wrong-typed or out-of-range pin (`tierOverride` / `mode`),
/// or any other type or limit violation — is a `ValidationError` (HTTP 400)
/// raised before the request reaches serve, not a `RejectionCode`. An unknown
/// namespace is a `NamespaceNotFoundError` (HTTP 404) carrying
/// `NamespaceRejectionCode`. The one remaining well-formed-but-rejected case is
/// a question that is not readable text.
enum RejectionCode {
    /// The question is not readable text in any language.
    GIBBERISH = "GIBBERISH"
}

/// The reason a request was rejected for a namespace that does not exist. One
/// value; a distinct enum from `RejectionCode` so a client handling
/// `NamespaceNotFoundError` (404) sees exactly this code, kept separate from the
/// 400 `QueryRejectedError` reasons.
enum NamespaceRejectionCode {
    /// The namespace does not exist or is not visible to the caller.
    UNKNOWN_NAMESPACE = "UNKNOWN_NAMESPACE"
}

/// Returned with HTTP 400 when a well-formed question is rejected by a
/// deterministic check before any tier runs, so no LLM call is made. Malformed
/// input is a `ValidationError` instead; see `RejectionCode`.
@error("client")
@httpError(400)
structure QueryRejectedError {
    /// Human-readable description of why the request was rejected.
    @required
    message: String

    /// Machine-readable reason for the rejection.
    @required
    rejectionCode: RejectionCode
}

/// Returned with HTTP 404 when a pinned tier produced no data for the query —
/// a "no results" outcome rather than a server error.
@error("client")
@httpError(404)
structure NoResultError {
    /// Human-readable description of the error.
    @required
    message: String

    // The pinned tier that produced no result: 1 = metric match,
    // 2 = structured query. A miss is a "no data found" outcome, not a 500.
    /// Pinned tier that produced no result (1 = metric match, 2 = structured query).
    tier: Integer
}

/// Returned with HTTP 409 when the namespace has no published ontology, so the
/// query cannot be resolved against a schema yet.
@error("client")
@httpError(409)
structure OntologyNotPublishedError {
    /// Human-readable description of the error.
    @required
    message: String

    /// Identifier of the namespace whose ontology is not published.
    namespaceId: String
}

/// Returned with HTTP 400 when a natural-language question cannot be translated
/// into an executable query against the ontology.
@error("client")
@httpError(400)
structure QueryTranslationError {
    /// Human-readable description of the error.
    @required
    message: String
}

/// Returned with HTTP 429 when the caller exceeds the request rate limit;
/// `retryAfterSeconds` indicates how long to wait before retrying.
@error("client")
@httpError(429)
structure RateLimitExceededError {
    /// Human-readable description of the error.
    @required
    message: String

    /// Number of seconds to wait before retrying the request.
    retryAfterSeconds: Integer
}

/// Returned with HTTP 502 when the virtual knowledge graph fails to execute the
/// generated SPARQL query.
///
/// Carries a fixed, client-safe message only. The failing query and the
/// backend's own error text are deliberately not returned: they name internal
/// schema objects and endpoints. Operators correlate a failure through the
/// request id instead.
@error("server")
@httpError(502)
structure VKGExecutionError {
    /// Human-readable description of the error.
    @required
    message: String
}

/// Returned with HTTP 502 when a backing data source cannot be reached to
/// answer the query; `dataSourceId` identifies the unavailable source.
@error("server")
@httpError(502)
structure DataSourceUnavailableError {
    /// Human-readable description of the error.
    @required
    message: String

    /// Identifier of the data source that could not be reached.
    dataSourceId: String
}

/// Returned with HTTP 504 when a query does not finish in time. For `RunSparqlQuery` that is a query
/// that runs past its 20 second budget: narrow it. When the data layer itself stops waiting after its
/// 29 second REST budget, `error` is `rest_deadline_exceeded` and `limitMs` is that budget; the
/// request may still be completing on the server.
@error("server")
@httpError(504)
structure QueryTimeoutError {
    /// Human-readable description of the error.
    @required
    message: String

    /// `rest_deadline_exceeded` when the data layer stopped waiting after its REST budget.
    error: String

    /// The REST budget in milliseconds, when `error` is set.
    limitMs: Integer
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Trace & Conformance
// ══════════════════════════════════════════════════════════════════════════════
/// One step in a query's execution trace, recording what ran, its status,
/// timing, and any tool used or conformance warnings raised.
structure TraceStep {
    /// Name of the execution step.
    @required
    step: String

    /// Status of the step (e.g. success or failure).
    @required
    status: String

    /// Duration of the step in milliseconds.
    durationMs: Long

    /// Additional detail about the step.
    detail: String

    /// A plain-language summary of the step, for example why a Tier-2 result
    /// was not used. It never names a table, column, query or ontology term,
    /// so it is returned to every caller, including one who can't see the
    /// schema (for whom `detail` is withheld).
    message: String

    /// Name of the tool invoked during the step, if any.
    toolUsed: String

    /// Identifier of the parallel group this step ran in, if any.
    parallelGroup: String

    /// Wall-clock time for the step in milliseconds.
    wallMs: Long

    /// Conformance warnings raised during the step. Capped, so a long result can
    /// have flagged rows with no warning listed; flaggedRows names every one.
    conformanceWarnings: ConformanceWarningList

    /// On a validation step: the positions (0-based) of every result row a rule
    /// flagged, apart from the capped warnings. Positions only, never values;
    /// withheld from a caller who can't see the schema, as the warnings are.
    /// Capped, so check flaggedRowCount.
    flaggedRows: FlaggedRowList

    /// On a validation step: how many distinct result rows were flagged. More
    /// than the length of flaggedRows when that list is capped.
    flaggedRowCount: Integer
}

list FlaggedRowList {
    member: Integer
}

/// A warning raised when a result row does not conform to the expected SHACL
/// shape, identifying the offending row and shape.
structure ConformanceWarning {
    /// Index of the result row that failed conformance.
    @required
    row: Integer

    /// Identifier of the SHACL shape that was violated.
    @required
    shape: String

    /// Human-readable description of the conformance warning.
    @required
    message: String

    /// Local name of the SHACL constraint component that was violated
    /// (e.g. "MaxInclusiveConstraintComponent"). Optional technical detail
    /// used to group violations by constraint kind in the trace UI; never
    /// contains the offending row value.
    component: String

    /// True when the violated value was DERIVED by a SHACL-AF `sh:rule` at
    /// query time rather than asserted by a source row. Lets a consumer tell
    /// "the source data is bad" from "a rule inferred a value that then failed
    /// a check". Derived triples are validated and discarded — they are never
    /// returned as query data. Absent/false means the value came from a row.
    derived: Boolean

    /// IRI of the entity that failed the check, set only for a validation of
    /// the namespace graph (documents), where there is no result row. Absent
    /// for validation of a database result.
    focusNode: String

    /// Name of the rule, as shown on the Rules page, that the violated shape
    /// belongs to. Free text written by a steward; never contains a row value.
    /// Absent for rules published before shapes carried their rule's name.
    rule: String
}

list ConformanceWarningList {
    member: ConformanceWarning
}

list TraceStepList {
    member: TraceStep
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Confidence
// ══════════════════════════════════════════════════════════════════════════════
/// A confidence score in [0, 1] for a query result, with an optional rationale
/// explaining how it was derived.
structure ConfidenceScore {
    /// Confidence score in the range [0, 1].
    @required
    score: Float

    /// Explanation of how the score was derived.
    rationale: String
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Supporting Content
// ══════════════════════════════════════════════════════════════════════════════
/// A knowledge-base chunk that supports an answer, with its text, source
/// document provenance, and relevance score.
structure SupportingContent {
    /// Identifier of the knowledge-base chunk.
    @required
    chunkId: String

    /// Text content of the chunk.
    @required
    text: CustomerData

    /// Opaque, unique identifier of the source document the chunk came from.
    /// Use this value to correlate chunks; it is not a display name.
    sourceDocumentId: String

    /// Human-readable original file name of the source document. This value is
    /// intended for display and is not guaranteed to be unique.
    sourceDocumentName: String

    /// Relevance score of the chunk to the query.
    relevanceScore: Float

    /// Entities annotated within the chunk.
    entityAnnotations: StringList
}

// Tier-3 responses additionally carry two DEPRECATED, undocumented aliases on each
// item for one release — `sourceDoc` (same value as `sourceDocumentId`) and `label`
// — so a client written against the previous runtime keeps rendering citations.
// They are not part of this contract; read `sourceDocumentId` / `sourceDocumentName`.
list SupportingContentList {
    member: SupportingContent
}

list StringList {
    member: String
}

/// A bounded, non-empty natural-language question or search query.
///
/// The bound is code points, so it does not shrink for non-Latin scripts. The
/// request BODY carrying it is separately capped at 8,192 bytes by the API's WAF
/// (`AWSManagedRulesCommonRuleSet` / `SizeRestrictions_BODY`), which runs ahead of
/// the service and answers `403 Forbidden` without explanation. A client should
/// therefore treat the practical ceiling as encoding-dependent — roughly 4000
/// code points for ASCII, 2725 for CJK, 2045 for astral-plane characters — and
/// keep the whole serialized body under 8 KB. Natural-language questions are far
/// below any of these; see `MAX_QUERY_CODEPOINTS` in `coa_common.constants` for
/// the measurements and why the WAF limit is left as it is.
///
/// Marked sensitive: the text is caller-authored and routinely carries business
/// data or personal information, so generated clients must not log it.
@length(min: 1, max: 4000)
@sensitive
string NaturalLanguageQuery

/// Customer data returned by or sent to a query: result cell values, knowledge-base
/// chunk text, synthesized answers, generated SQL/SPARQL, and dimension filter
/// values. Marked sensitive so generated clients keep it out of logs.
@sensitive
string CustomerData

/// Tier-3 execution mode for a query. Orthogonal to the tier cascade.
enum QueryMode {
    /// Single-shot retrieval and synthesis.
    STANDARD = "standard"

    /// Multi-step reasoning loop. Higher recall, much slower (p50 ~90s).
    DEEP_REASONING = "deep-reasoning"

    /// Deprecated pre-rename spelling of `deep-reasoning`; still accepted.
    AGENTIC = "agentic"
}

/// A bounded list of filter values (source identifiers, entity names, or
/// relationship IRIs) that restricts a retrieval or traversal.
@length(max: 50)
list FilterValueList {
    member: FilterValue
}

/// A single filter value.
@length(min: 1, max: 2048)
string FilterValue

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Result Rows (Tier 1/2 tabular data)
// ══════════════════════════════════════════════════════════════════════════════
map ResultRow {
    key: String
    value: CustomerData
}

list ResultRowList {
    member: ResultRow
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Graph Context
// ══════════════════════════════════════════════════════════════════════════════
/// Graph context accompanying an answer: the entities and relationships that
/// were traversed or cited.
structure GraphContext {
    /// Entities traversed or cited for the answer. Bounded to 200 entities per
    /// response; a traversal that reached more is reported through
    /// `metadata.degradedSources` and the processing trace.
    entities: EntityList

    /// Relationships traversed or cited for the answer. Bounded to 500
    /// relationships per response; a traversal that reached more is reported
    /// through `metadata.degradedSources` and the processing trace. A relationship
    /// the graph carries without a predicate identifier cannot be represented (see
    /// `predicateUri`) and is reported the same way, so an empty list is never
    /// ambiguous between "none found" and "all discarded".
    relationships: RelationshipList
}

/// An entity (graph node) with its IRI, human-readable label, optional type, and
/// arbitrary properties.
structure Entity {
    /// IRI identifying the entity.
    @required
    uri: String

    /// Human-readable label for the entity.
    @required
    label: String

    /// Type (class IRI) of the entity, if known.
    type: String

    /// Arbitrary key-value properties of the entity. The reserved
    /// `supportingStatements` key contains a JSON-encoded string array of
    /// graph-only evidence. Decode that value as JSON before reading it.
    properties: PropertyMap
}

/// A directed relationship between two entities, identified by source, predicate,
/// and target IRIs.
structure Relationship {
    /// IRI of the source entity.
    @required
    sourceUri: String

    /// IRI of the predicate linking source to target. A property-graph edge that
    /// carries only a human-readable predicate string is given a stable,
    /// tenant-scoped synthetic identifier in the `urn:coa:graph-predicate:` scheme,
    /// derived from that string. Treat such a value as an opaque identity for
    /// correlating edges within one namespace, not as an ontology predicate IRI.
    @required
    predicateUri: String

    /// IRI of the target entity.
    @required
    targetUri: String

    /// Human-readable label for the predicate.
    predicateLabel: String
}

list EntityList {
    member: Entity
}

list RelationshipList {
    member: Relationship
}

/// String-valued entity properties. `supportingStatements` is reserved for a
/// JSON-encoded string array of graph-only evidence. It is bounded to 100
/// statements per entity, 1,000 characters and 2,000 UTF-8 bytes per statement,
/// and 4,000 characters and 6,000 UTF-8 bytes across an assembled graph context.
map PropertyMap {
    key: String
    value: String
}

/// The IRI a graph traversal starts from: an absolute `http`/`https` IRI or a
/// `urn:` name.
///
/// The character set excludes whitespace and the characters that could end or
/// escape an IRI reference in the generated graph query (`<>"{}|\^` and
/// backtick), plus `;`. A value outside it is rejected with 400 rather than
/// silently matching nothing.
@length(min: 1, max: 2048)
@pattern("^(https?://[^\\s<>\"{}|\\\\^`;]+|urn:[a-zA-Z0-9][a-zA-Z0-9._:-]*)$")
string TraversalStartUri

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Enums
// ══════════════════════════════════════════════════════════════════════════════
/// Direction to follow relationships when traversing the graph.
enum TraversalDirection {
    /// Follow relationships pointing away from the start entity.
    OUTGOING = "outgoing"

    /// Follow relationships pointing toward the start entity.
    INCOMING = "incoming"

    /// Follow relationships in both directions.
    BOTH = "both"
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Dimension Filters
// ══════════════════════════════════════════════════════════════════════════════
/// Comparison operator applied by a DimensionFilter.
///
/// Equality is the only supported comparison: Tier-1 binds the value as a bare
/// SQL literal into a governed metric's template, which expresses `=` and nothing
/// else. Declared as an enum rather than a free-form String so a client asking
/// for an unsupported comparison is rejected by the contract instead of having it
/// silently applied as equality — a wrong answer returned with a 200.
enum DimensionOperator {
    /// Match rows whose dimension equals the value.
    EQUALS = "="
}

/// A filter constraining a query to rows matching a dimension value, with an
/// optional comparison operator (defaults to equality).
///
/// Server-side invariants NOT expressible as Smithy traits, enforced at
/// validation (a violation is a 400, see the Context Manager's InvokeRequest):
///   - `name` must be non-blank, and is trimmed before use.
///   - `name` is matched case-insensitively, and must be UNIQUE across the list —
///     a mapping cannot express two values for one dimension. (`@uniqueItems`
///     would not capture this: it compares whole structures, so two filters on
///     the same name with different values would still pass.)
///   - every filter must be applicable by the resolved metric; a filter the
///     metric cannot apply fails closed rather than being dropped.
structure DimensionFilter {
    /// Name of the dimension to filter on.
    @required
    @length(min: 1, max: 256)
    name: String

    /// Value to match for the dimension. For compatibility, the server also
    /// accepts a JSON number (finite) or boolean here and binds it as a typed
    /// literal; `null`, objects, and arrays are rejected.
    @required
    @length(max: 4000)
    value: CustomerData

    /// Comparison operator to apply (defaults to equality). An empty or
    /// whitespace-only string is treated as absent.
    operator: DimensionOperator
}

list DimensionFilterList {
    member: DimensionFilter
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Query Result (top-level response)
// ══════════════════════════════════════════════════════════════════════════════
/// The top-level result of a query: the answering tier, confidence, tabular
/// rows and/or a synthesized answer, the query that ran, supporting content,
/// graph context, and an execution trace.
structure QueryResult {
    /// The answering tier that produced this result.
    @required
    tier: Integer

    @required
    confidence: ConfidenceScore

    /// Tabular result rows returned by the query.
    resultRows: ResultRowList

    /// Natural-language answer synthesized from the results.
    synthesizedAnswer: CustomerData

    /// The query that was executed to produce the result.
    queryUsed: CustomerData

    /// The SPARQL query generated for the result, if any.
    sparqlGenerated: CustomerData

    /// Knowledge-base chunks supporting the answer.
    supportingContent: SupportingContentList

    graphContext: GraphContext

    /// Step-by-step execution trace of the query.
    @required
    trace: TraceStepList

    /// Version of the ontology the query ran against.
    ontologyVersion: String

    /// Identifiers of the data sources that contributed to the result.
    dataSources: StringList

    /// Whether the result is partial (incomplete).
    partial: Boolean

    /// The execution mode that produced this result: "standard" or
    /// "deep-reasoning". Deep Reasoning is a mode orthogonal to the tier
    /// cascade, so a client labels an answer by this field rather than
    /// inferring mode from `tier` (a Deep Reasoning answer resolves at tier 3
    /// but is not Standard mode's Tier-3 result). Absent on responses that do
    /// not set it.
    executionMode: String

    /// Text-LLM usage for this request. Present only when the request
    /// set `includeLlmUsage`.
    llmUsage: LlmUsageMetrics

    /// Set when the router asks a follow-up instead of answering because the
    /// question has more than one meaning. `synthesizedAnswer` carries the same
    /// question and options as prose.
    clarification: Clarification

    /// Set when no answer was produced for a reason other than an error:
    /// `NO_ANSWERING_SOURCE` when no tier the question needs can run in the
    /// namespace, `TASK_TIMEOUT` when a multi-step task ran out of time before
    /// any sub-question finished.
    outcomeCode: QueryOutcomeCode

    /// Every row the answer's figures come from (governed metric, SQL or
    /// SPARQL), each tagged with the source query that produced it.
    structuredRows: StructuredRowList

    /// The source queries behind `structuredRows`. The `query` text follows the
    /// same rule as `queryUsed`: it is returned only when `includeDebugInfo` is
    /// honoured for the caller.
    sqlSources: SqlSourceList

    /// One list of the answer's citations: `sql` for figures, `doc` for
    /// document statements and `sub` for a task plan's sub-answers.
    citations: CitationList

    /// The plan a multi-step question was split into.
    taskPlan: TaskPlan

    /// Each sub-question's or each part's answer, for task plans and compound
    /// questions.
    subAnswers: SubAnswerList

    /// Sources that failed or came back empty when `partial` is true.
    degradedSources: StringList

    /// True when a Tier-2 result was found but not used, and a later tier or
    /// mode produced this answer instead. Absent when nothing was dropped.
    fallback: Boolean

    /// Why the Tier-2 result was not used. Present only when `fallback` is true.
    fallbackReason: FallbackReason

    /// The Tier-2 result that was not used: which engine produced it, its
    /// confidence and the threshold it fell below, and how many rows it had.
    /// Present only when `fallback` is true. When a request drops more than one
    /// result, this describes the last one; the trace records each.
    droppedResult: DroppedResult
}

/// Why a Tier-2 result was not used. Clients must tolerate values added later.
enum FallbackReason {
    /// The result's confidence was below the Tier-2 confidence threshold
    /// (`TIER2_CONFIDENCE_FLOOR`, default 0.3), so a later tier or mode answered.
    TIER2_LOW_CONFIDENCE = "tier2_low_confidence"
}

/// A Tier-2 result that was found but not used.
structure DroppedResult {
    /// The tier that produced the result (always 2).
    tier: Integer

    /// The Tier-2 engine that produced the result, for example `nl_to_sql`,
    /// `nl_to_sparql`, `ontop` or `deep-reasoning`.
    strategy: String

    /// The engine's self-reported confidence in the result.
    confidence: Double

    /// The confidence threshold the result fell below.
    threshold: Double

    /// How many rows the result had, after the `maxResults` cap.
    rowCount: Integer

    /// Whether the rows were cut at the `maxResults` cap.
    truncated: Boolean

    /// The SQL behind the result. Follows the same rule as `queryUsed`: returned
    /// only when `includeDebugInfo` is honoured for the caller (`viewSource`).
    queryUsed: CustomerData

    /// The SPARQL behind the result (NL→SPARQL or Ontop). Follows the same rule
    /// as `sparqlGenerated`: returned only when `includeDebugInfo` is honoured
    /// for the caller (`viewOntology`).
    sparqlGenerated: CustomerData
}

/// Provider-reported text-LLM usage incurred while answering one request.
/// Model-level totals let downstream observability apply its own versioned
/// pricing without coupling Serve deployments to AWS rate changes.
structure LlmUsageMetrics {
    /// Input tokens across every accounted text-LLM call.
    @required
    inputTokens: Long

    /// Output tokens across every accounted text-LLM call.
    @required
    outputTokens: Long

    /// Token totals grouped by the exact model id used for each call.
    @required
    perModel: LlmModelUsageList

    /// False when any call's usage was unknown or unfinished.
    @required
    complete: Boolean
}

list LlmModelUsageList {
    member: LlmModelUsage
}

/// Provider-reported token totals for one exact model.
structure LlmModelUsage {
    /// Bedrock model or inference-profile id.
    @required
    modelId: String

    /// Input tokens accumulated across calls to this model.
    @required
    inputTokens: Long

    /// Output tokens accumulated across calls to this model.
    @required
    outputTokens: Long

    /// Largest input-token count observed for a single call to this model.
    /// Downstream pricing uses this to detect unsupported long-context rates.
    @required
    maxInputTokensPerCall: Long
}

/// Why a query produced no answer without an error.
enum QueryOutcomeCode {
    /// No tier the question needs can run in the namespace.
    NO_ANSWERING_SOURCE = "NO_ANSWERING_SOURCE"

    /// A multi-step task ran out of time before any sub-question finished.
    TASK_TIMEOUT = "TASK_TIMEOUT"
}

/// A follow-up question returned instead of an answer when the question has
/// more than one meaning.
structure Clarification {
    /// Identifier the client sends back in `answersClarification.id`.
    @required
    clarificationId: String

    /// The follow-up question, for example which of two metrics was meant.
    @required
    question: CustomerData

    /// The possible meanings.
    @required
    options: ClarificationOptionList
}

/// Two to five possible meanings of an ambiguous question.
@length(min: 2, max: 5)
list ClarificationOptionList {
    member: ClarificationOption
}

/// One meaning of an ambiguous question.
structure ClarificationOption {
    /// Identifier of the option within its clarification.
    @required
    id: String

    /// Short text shown to the user.
    @required
    label: CustomerData

    /// The original question reworded to this meaning. A client that offers the
    /// option sends this as `query` in the reply.
    @required
    query: CustomerData
}

/// A reply to a clarification.
structure ClarificationAnswer {
    /// The `clarificationId` being answered.
    @required
    @length(min: 1, max: 128)
    id: String

    /// The user's own answer, when they typed one instead of choosing an option.
    /// The request's `query` is then the original question.
    text: NaturalLanguageQuery
}

/// A result row tagged with the source query that produced it.
structure StructuredRow {
    /// Column values of the row.
    @required
    values: ResultRow

    /// The `id` of the `sqlSources` entry the row came from.
    @required
    sqlSourceId: String
}

/// Rows the answer's figures come from.
list StructuredRowList {
    member: StructuredRow
}

/// How a source query was produced.
enum SqlSourceKind {
    /// A governed metric resolved by Tier 1.
    METRIC = "metric"

    /// SQL written by Tier 2's NL→SQL strategy.
    NL_TO_SQL = "nl_to_sql"

    /// SPARQL answered through Ontop.
    ONTOP = "ontop"
}

/// A source query behind some of the answer's rows.
structure SqlSource {
    /// Identifier referenced by rows and citations, for example `sql:1`.
    @required
    id: String

    /// How the query was produced.
    @required
    kind: SqlSourceKind

    /// The SQL or SPARQL text. Returned only when `includeDebugInfo` is honoured
    /// for the caller.
    query: CustomerData

    /// The data source the query ran against, when it ran against exactly one
    /// known source (a governed metric, or a graph-source SPARQL query). Absent for
    /// SQL that the writer composes across the namespace's sources.
    dataSourceId: String
}

/// Source queries behind the answer's rows.
list SqlSourceList {
    member: SqlSource
}

/// What a citation points at.
enum CitationSourceType {
    /// A source query in `sqlSources`.
    SQL = "sql"

    /// A document passage in `supportingContent`.
    DOC = "doc"

    /// A sub-answer in `subAnswers`.
    SUB = "sub"
}

/// One citation in the answer, referenced in `synthesizedAnswer` as
/// `[^<sourceType>:<n>]`.
structure Citation {
    /// What the citation points at.
    @required
    sourceType: CitationSourceType

    /// Identifier of the cited item, for example `sql:1`, a chunk ID or `sq2`.
    @required
    sourceId: String
}

/// The answer's citations.
list CitationList {
    member: Citation
}

/// The sub-questions a multi-step question was split into.
structure TaskPlan {
    /// Identifier of the task, also recorded in the route log.
    @required
    taskId: String

    /// The sub-questions, in dependency order.
    @required
    subQuestions: SubQuestionList
}

/// One sub-question of a task plan.
structure SubQuestion {
    /// Identifier of the sub-question, for example `sq1`.
    @required
    id: String

    /// The sub-question as it was asked, with earlier answers filled in.
    @required
    text: CustomerData

    /// Identifiers of the sub-questions whose answers this one needs.
    dependsOn: StringList
}

/// Sub-questions of a task plan.
@length(max: 5)
list SubQuestionList {
    member: SubQuestion
}

/// The answer to one sub-question of a task plan or one part of a compound
/// question.
structure SubAnswer {
    /// Identifier of the sub-question or part.
    @required
    id: String

    /// The sub-question or part as it was asked.
    @required
    question: CustomerData

    /// The answer, or a one-line note when it could not be answered.
    answer: CustomerData

    /// The tier that answered, when a single tier did.
    tier: Integer

    /// "standard" or "deep-reasoning", as in `executionMode`.
    executionMode: String

    /// The citations for this answer.
    citations: CitationList

    /// Whether this answer is incomplete or missing.
    partial: Boolean
}

/// Answers to sub-questions or parts.
list SubAnswerList {
    member: SubAnswer
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Schema (for DescribeSchema)
// ══════════════════════════════════════════════════════════════════════════════
/// A class in the namespace's queryable schema, with its IRI, label, optional
/// description, properties, and parent class.
structure SchemaClass {
    /// IRI identifying the class.
    @required
    uri: String

    /// Human-readable label for the class.
    @required
    label: String

    /// Description of the class.
    description: String

    /// Properties defined on the class.
    properties: SchemaPropertyList

    /// IRI of the parent class, if any.
    parentClass: String
}

/// A property of a schema class, with its IRI, label, value range (datatype or
/// target class), and optional description.
structure SchemaProperty {
    /// IRI identifying the property.
    @required
    uri: String

    /// Human-readable label for the property.
    @required
    label: String

    /// Value range of the property (datatype or target class).
    range: String

    /// Description of the property.
    description: String
}

list SchemaClassList {
    member: SchemaClass
}

list SchemaPropertyList {
    member: SchemaProperty
}

// ══════════════════════════════════════════════════════════════════════════════
// Shared Shapes — Query strategy
// ══════════════════════════════════════════════════════════════════════════════
/// Which Tier-2 engine answers a structured query. Absent = the serve default
/// (``nl_to_sql_first``).
///
/// This is a DIFFERENT axis from ``mode``: ``mode`` chooses whether the whole
/// T1→T2→T3 cascade is replaced by the Tier-3 reasoning loop, while ``strategy``
/// chooses which engine answers within Tier 2. Both were called "agentic" before
/// the rebrand, which is why the distinction is spelled out here.
///
/// An explicit value is caller intent and is never overridden by automatic tier
/// gating or per-query Tier-2 pruning.
enum QueryStrategy {
    /// Run Ontop and NL→SQL in parallel; return the higher-confidence answer.
    BEST = "best"

    /// Ontop only — the R2RML/VKG semantic path. No NL→SQL fallback.
    ONTOP = "ontop"

    /// NL→SQL only. No Ontop fallback.
    NL_TO_SQL = "nl_to_sql"

    /// Ontop first, falling back to NL→SQL.
    ONTOP_FIRST = "ontop_first"

    /// NL→SQL first, falling back to Ontop. The serve default.
    NL_TO_SQL_FIRST = "nl_to_sql_first"

    /// The bounded tool-use agent only. Opt-in; never reached as a fallback.
    DEEP_REASONING = "deep-reasoning"

    /// Native graph strategy only — NL→SPARQL executed directly against the
    /// matched RDF_SPARQL source's endpoint (no VKG, no SQL). Auto-selected for
    /// namespaces with a graph source; never a fallback for a SQL-only namespace.
    NL_TO_SPARQL = "nl_to_sparql"
}

// ══════════════════════════════════════════════════════════════════════════════
// Operations
// ══════════════════════════════════════════════════════════════════════════════
// ── Query ────────────────────────────────────────────────────────────────────
/// Answer a natural-language question against the namespace. Routes through the
/// tiered resolver (metric match → structured query → knowledge-base retrieval)
/// and returns a typed result with confidence and an execution trace.
/// Optional query fields can also be supplied in a JSON `options` object. Each
/// non-null top-level option takes precedence over the nested value.
/// `namespaceId` and `query` are always supplied separately.
@http(method: "POST", uri: "/namespaces/{namespaceId}/query")
operation Query {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Natural-language question to answer.
        @required
        query: NaturalLanguageQuery

        /// Whether to execute the generated query (versus translate only).
        execute: Boolean

        /// Pin resolution to a specific tier (1, 2 or 3), bypassing automatic routing.
        @range(min: 1, max: 3)
        tierOverride: Integer

        /// Execution mode: "standard" (single-shot) or "deep-reasoning" (multi-step
        /// reasoning loop). Orthogonal to the tier cascade. Absent = the serve
        /// deployment default. Deep reasoning is higher-recall but much slower
        /// (p50 ~90s), so a caller behind a short client timeout should send
        /// "standard". "agentic" is the deprecated pre-rename spelling of
        /// "deep-reasoning" and is still accepted.
        mode: QueryMode

        /// Whether the response may be a clarification instead of an answer.
        /// Defaults to true. Set false for callers with no person to answer a
        /// follow-up, such as benchmark runs, scheduled jobs and autonomous agents:
        /// an ambiguous question is then answered with its most likely meaning,
        /// and the answer says which meaning it used.
        allowClarification: Boolean

        /// Marks the request as a reply to an earlier clarification. A reply is
        /// answered and never gets another clarification.
        answersClarification: ClarificationAnswer

        /// Which Tier-2 engine answers a structured query. Absent = the serve
        /// default (``nl_to_sql_first``). Orthogonal to ``mode`` — see
        /// ``QueryStrategy``. Ignored when the resolved tier is not 2.
        strategy: QueryStrategy

        /// Dimension filters to constrain the query.
        @length(max: 100)
        dimensions: DimensionFilterList

        /// Maximum time to wait for the query, in milliseconds. A caller may
        /// narrow the service's own REST budget (29,000 ms) but not widen it.
        @range(min: 1, max: 29000)
        timeoutMs: Long

        /// Whether to include supporting content in the response. When false,
        /// `supportingContent` and the `supportingStatements` property of each
        /// `graphContext` entity are omitted; the entities and relationships are
        /// still returned.
        includeSupporting: Boolean

        /// When true, include the generated SQL (`queryUsed`) and SPARQL
        /// (`sparqlGenerated`) in the response for debugging and observability.
        /// Defaults to false on this API; when unset or false, both fields are
        /// omitted. The MCP `query` tool and the Playground default it to true.
        ///
        /// **Security:** these fields expose internal schema, so each is gated on
        /// the right to see the schema it reveals: `queryUsed` (table and column
        /// names, joins) on `viewSource`, and `sparqlGenerated` (ontology class
        /// and property names) on `viewOntology`. A caller lacking a right still
        /// gets a successful response, with that field omitted.
        includeDebugInfo: Boolean

        /// Maximum number of result rows to return.
        @range(min: 1, max: 10000)
        maxResults: Integer

        /// When true, include `llmUsage` (provider-reported text-LLM tokens,
        /// grouped by model for downstream pricing) in
        /// the result. Observability only; it never changes how the query runs.
        includeLlmUsage: Boolean

        /// When true, NL-to-SPARQL (`strategy: "nl_to_sparql"`) also checks the
        /// names a question uses against the labels stored in the graph source,
        /// not only for an exact stored match. These checks help write the query;
        /// they do not change which rows a valid query returns. Absent = the deployment
        /// default; an explicit false turns the checks off. The MCP `query` tool
        /// takes the same parameter.
        nameCatalog: Boolean

        /// Per-request SHACL blocking mode. When true, result rows that
        /// fail conformance against the namespace's published SHACL shapes are
        /// WITHHELD from the response (drop-and-log) rather than merely annotated.
        /// Absent = the serve deployment default (informational/non-blocking,
        /// rows never dropped).
        shaclBlocking: Boolean

        /// Per-request opt-in for the SHACL denial-explanation layer.
        /// When true AND a Bedrock explain guardrail is configured server-side,
        /// rows that fail conformance carry a plain-language explanation generated
        /// from the SANITIZED findings only (constraint identity + message; never
        /// the row's cell values). Absent/false = no explanation is generated
        /// (default off). With no guardrail configured the server fails closed and
        /// returns no explanation even when this is true.
        explainViolations: Boolean
    }

    output := {
        @required
        result: QueryResult

        /// Identifier of the request, for tracing and support.
        requestId: String

        /// Identifier of the session the request belongs to.
        sessionId: String
    }

    errors: [
        ValidationError
        QueryRejectedError
        AccessDeniedError
        NamespaceNotFoundError
        NoResultError
        OntologyNotPublishedError
        QueryTranslationError
        VKGExecutionError
        DataSourceUnavailableError
    ]
}

// ── TranslateSPARQL ──────────────────────────────────────────────────────────
/// Translate a natural-language question into SPARQL against the namespace's
/// ontology without executing it. Useful for previewing or debugging the query
/// the resolver would run.
@http(method: "POST", uri: "/namespaces/{namespaceId}/translate")
operation TranslateSPARQL {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Natural-language question to translate into SPARQL.
        @required
        query: NaturalLanguageQuery
    }

    output := {
        /// The SPARQL query generated from the question. Empty (with a
        /// confidence score of 0) when the question could not be translated,
        /// for example when the namespace maps no ontology class the question
        /// can reach; this is a successful result, not an error.
        /// QueryTranslationError is returned only when translation itself fails
        /// (timeout or exception).
        @required
        sparqlQuery: String

        @required
        confidence: ConfidenceScore

        /// Step-by-step trace of the translation.
        @required
        trace: TraceStepList

        /// Version of the ontology the query was generated against.
        ontologyVersion: String
    }

    errors: [
        ValidationError
        NamespaceNotFoundError
        OntologyNotPublishedError
        QueryTranslationError
    ]
}

// ── RunSparqlQuery ───────────────────────────────────────────────────────────
/// One result row of a SPARQL query over the VKG; an unbound variable is null.
@sparse
list SparqlResultRow {
    member: Document
}

/// Result rows of a SPARQL query over the VKG.
list SparqlResultRowList {
    member: SparqlResultRow
}

/// Run the caller's own SPARQL `SELECT` or `ASK` over the namespace's virtual
/// knowledge graph (the Ontology designer's query console). The VKG translates it to
/// SQL, the SQL firewall applies the caller's grants, and the SQL runs: at most
/// 1,000 rows within 20 seconds. The query may not name graphs (`FROM`,
/// `FROM NAMED`, `GRAPH`) or call `SERVICE`. Before the VKG translates it, the
/// classes and properties every answer of it needs are checked against the
/// namespace's graph; one inside `OPTIONAL`, `MINUS`, a `FILTER` or a subquery,
/// or in only one branch of a `UNION`, is left to the VKG.
///
/// Errors: 400 `ValidationError` for a query the guard refuses; for one whose
/// answers need an IRI that is not a class or property of the deployed ontology,
/// or a term with no table mapping (a class no table maps, or a property deploy
/// marked unmapped), each named in the message; for any other query that no
/// table mapping matches; and for one that reads a column the source no longer
/// has although the deployed ontology version still maps it (the message names
/// the column, and its table when the SQL tells it, only for a caller who may see
/// the source schema: `viewSource` on the namespace). 400 `QueryTranslationError`
/// when the VKG cannot translate it. 403 when the caller may not query the
/// namespace or a table the SQL reads, or may not see its ontology
/// (`viewOntology`; a `data-analyst` is schema-blind). 502 when the query cannot
/// run for another reason. 503 when the namespace's VKG is not
/// running or not ready (no version is deployed, or it is reloading), so the
/// query never reached it, or when it still serves another ontology version than
/// the deployed one (it is reloading after a deploy, or its reload failed); the
/// message then names both versions. 504 `QueryTimeoutError` when it does not finish in time.
@http(method: "POST", uri: "/namespaces/{namespaceId}/sparql")
operation RunSparqlQuery {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// The SPARQL query (at most 20,000 characters).
        @required
        @length(min: 1, max: 20000)
        sparql: String
    }

    output := {
        /// Column names; `result` for `ASK`.
        @required
        columns: StringList

        /// At most 1,000 rows of plain values, in column order.
        @required
        rows: SparqlResultRowList

        /// Rows returned.
        @required
        rowCount: Integer

        /// True when the query had more rows than were returned.
        @required
        truncated: Boolean

        /// The SQL that ran, as the engine ran it: after the firewall, source
        /// qualification and the executor's row cap, which asks for more rows than
        /// are returned to tell whether there were more. Only for a caller who may
        /// see the source schema (`viewSource` on the namespace), as with the SQL
        /// that `includeDebugInfo` returns. Withheld when that cannot be evaluated.
        executedSql: String
    }

    errors: [
        ValidationError
        AccessDeniedError
        NamespaceNotFoundError
        QueryTranslationError
        DataSourceUnavailableError
        QueryTimeoutError
    ]
}

// ── KBSearch ─────────────────────────────────────────────────────────────────
/// Semantic search over the namespace's document knowledge base, returning
/// ranked supporting chunks with their source provenance.
@http(method: "POST", uri: "/namespaces/{namespaceId}/kb/search")
operation KBSearch {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Natural-language search query.
        @required
        query: NaturalLanguageQuery

        /// Maximum number of chunks to return.
        @range(min: 1, max: 100)
        topK: Integer

        /// Minimum relevance score a chunk must meet to be returned. Relevance
        /// scores are non-negative; no upper bound is set because the scale
        /// depends on the index's similarity metric.
        @range(min: 0)
        minScore: Float

        /// Not yet supported; a non-empty value is rejected with 400. Reserved
        /// for restricting results to these source document identifiers. An
        /// empty list is accepted and restricts nothing.
        sourceFilter: FilterValueList

        /// Not yet supported; a non-empty value is rejected with 400. Reserved
        /// for restricting results to chunks annotated with these entities. An
        /// empty list is accepted and restricts nothing.
        entityFilter: FilterValueList
    }

    output := {
        /// Ranked supporting chunks matching the query.
        @required
        chunks: SupportingContentList

        /// Step-by-step trace of the search.
        @required
        trace: TraceStepList

        /// Identifier of the embedding model used for the query.
        queryEmbeddingModel: String
    }

    errors: [
        ValidationError
        NamespaceNotFoundError
    ]
}

// ── GraphTraverse ────────────────────────────────────────────────────────────
/// Traverse the knowledge graph outward from a starting entity URI, following
/// relationships up to a maximum depth in the requested direction.
@http(method: "POST", uri: "/namespaces/{namespaceId}/graph/traverse")
operation GraphTraverse {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// IRI of the entity to start traversal from.
        @required
        startUri: TraversalStartUri

        /// Maximum traversal depth from the starting entity. Defaults to 2.
        /// Depths above 2 are accepted but currently traverse 2 hops.
        @range(min: 1, max: 5)
        maxDepth: Integer

        /// Predicate IRIs to follow. When empty, every predicate except
        /// `rdf:type`, `rdfs:label` and
        /// `https://ontology-workbench.local/vocab#definedBy` is followed; name
        /// `definedBy` here to follow it.
        relationshipFilter: FilterValueList

        /// Accepted and validated, but not yet applied: traversal currently
        /// follows relationships in both directions. Defaults to `both`.
        direction: TraversalDirection

        /// Maximum number of entities to return. Defaults to 100.
        @range(min: 1, max: 1000)
        maxResults: Integer
    }

    output := {
        /// Entities reached during traversal.
        @required
        entities: EntityList

        /// Relationships traversed.
        @required
        relationships: RelationshipList

        /// Step-by-step trace of the traversal.
        @required
        trace: TraceStepList
    }

    errors: [
        ValidationError
        NamespaceNotFoundError
        OntologyNotPublishedError
    ]
}

// ── DescribeSchema ───────────────────────────────────────────────────────────
/// Describe the namespace's queryable schema: classes and their properties
/// across every ontology loaded into the namespace (induced, foundational,
/// uploaded). Proxies to the ontology-engine ``/graph/schema`` route via the
/// ontology-api-proxy Lambda — the same source the MCP ``describe_schema``
/// tool reads, so an agent and a UI see the same schema.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/schema")
operation DescribeSchema {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Whether to include class properties in the response.
        @httpQuery("includeProperties")
        includeProperties: Boolean

        /// Maximum number of classes to return.
        @httpQuery("maxResults")
        @range(min: 1, max: 1000)
        maxResults: Integer
    }

    output := {
        /// The classes in the namespace's schema.
        @required
        classes: SchemaClassList

        /// Version of the ontology described.
        ontologyVersion: String
    }

    errors: [
        ValidationError
        NamespaceNotFoundError
        OntologyNotPublishedError
    ]
}

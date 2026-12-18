// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Metric service operations and shapes
$version: "2"

namespace com.amazon.semanticcontext.metric

use com.amazon.semanticcontext.common#AccessDeniedError
use com.amazon.semanticcontext.common#ClientToken
use com.amazon.semanticcontext.common#ConflictError
use com.amazon.semanticcontext.common#NotFoundError
use com.amazon.semanticcontext.common#PaginatedInput
use com.amazon.semanticcontext.common#PaginatedOutput
use com.amazon.semanticcontext.common#PaginationToken
use com.amazon.semanticcontext.common#PresignedUrl
use com.amazon.semanticcontext.common#ServiceUnavailableError
use com.amazon.semanticcontext.common#Uuid
use com.amazon.semanticcontext.common#ValidationError
use com.amazon.semanticcontext.common#ValidationLossList
use com.amazon.semanticcontext.common#ValidationRefusalList

// ── input-bound suppressions for our shapes only ─────────────────────────────────
// main's input-bounds linters (linters.smithy) stay on for every other shape. These members keep today's
// wire (no new @length/@range in the main catch-up); their bounds come in a separate clients-first change.
apply DimensionJoinMap$key @suppress(["InputStringMissingLength"])

apply DimensionMap$key @suppress(["InputStringMissingLength"])

apply DimensionMap$value @suppress(["InputStringMissingLength"])

apply DocumentList$member @suppress(["InputDocumentNotAllowlisted"])

apply EvaluateFilter$dimension @suppress(["InputStringMissingLength"])

apply EvaluateFilter$field @suppress(["InputStringMissingLength"])

apply EvaluateFilter$value @suppress(["InputDocumentNotAllowlisted"])

apply EvaluateFilter$values @suppress(["InputCollectionMissingLength"])

apply EvaluateFilterValueList$member @suppress(["InputDocumentNotAllowlisted"])

apply EvaluateGroupBy$field @suppress(["InputStringMissingLength"])

apply EvaluateCall$entity @suppress(["InputStringMissingLength"])

apply EvaluateCall$expectedMetricRevisions @suppress(["InputCollectionMissingLength"])

apply EvaluateCall$filters @suppress(["InputCollectionMissingLength"])

apply EvaluateCall$groupBy @suppress(["InputCollectionMissingLength"])

apply EvaluateCall$limit @suppress(["InputNumberMissingRange"])

apply EvaluateCall$maxMembers @suppress(["InputNumberMissingRange"])

apply EvaluateCall$metrics @suppress(["InputCollectionMissingLength"])

apply EvaluateCall$orderBy @suppress(["InputCollectionMissingLength"])

apply EvaluateCall$segmentGroups @suppress(["InputCollectionMissingLength"])

apply EvaluateCall$segments @suppress(["InputCollectionMissingLength"])

apply EvaluateMetricsInput$timeoutMs @suppress(["InputNumberMissingRange"])

apply EvaluateOrderByList$member @suppress(["InputStringMissingLength"])

apply EvaluateParamMap$key @suppress(["InputStringMissingLength"])

apply EvaluateParamMap$value @suppress(["InputDocumentNotAllowlisted"])

apply EvaluateRevisionMap$key @suppress(["InputStringMissingLength"])

apply EvaluateRevisionMap$value @suppress(["InputNumberMissingRange"])

apply EvaluateSegment$expectedRevision @suppress(["InputNumberMissingRange"])

apply EvaluateSegment$params @suppress(["InputCollectionMissingLength"])

apply EvaluateSegment$polarity @suppress(["InputStringMissingLength"])

apply EvaluateSegment$preset @suppress(["InputStringMissingLength"])

apply EvaluateSegment$segment @suppress(["InputStringMissingLength"])

// A group's size rules are typed refusals, not framework 400s.
apply EvaluateSegmentGroup$segments @suppress(["InputCollectionMissingLength"])

apply EvaluateTimeRange$basePeriod @suppress(["InputStringMissingLength"])

apply EvaluateTimeRange$calendar @suppress(["InputStringMissingLength"])

apply EvaluateTimeRange$end @suppress(["InputStringMissingLength"])

apply EvaluateTimeRange$period @suppress(["InputStringMissingLength"])

apply EvaluateTimeRange$reference @suppress(["InputStringMissingLength"])

apply EvaluateTimeRange$start @suppress(["InputStringMissingLength"])

apply FragmentSpec$dimensionJoins @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$dimensions @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$filters @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$joins @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$measures @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$memberKey @suppress(["InputStringMissingLength"])

apply FragmentSpec$numeric @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$parameters @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$presets @suppress(["InputCollectionMissingLength"])

apply FragmentSpec$subject @suppress(["InputCollectionMissingLength"])

apply FragmentStringList$member @suppress(["InputStringMissingLength"])

apply GetSegmentInput$segmentId @suppress(["InputStringMissingLength"])

apply JoinOn$left @suppress(["InputStringMissingLength"])

apply JoinOn$right @suppress(["InputStringMissingLength"])

apply MetricAllowedValueList$member @suppress(["InputStringMissingLength"])

apply MetricFilter$column @suppress(["InputStringMissingLength"])

apply MetricFilter$param @suppress(["InputStringMissingLength"])

apply MetricFilter$value @suppress(["InputStringMissingLength"])

apply MetricJoin$alias @suppress(["InputStringMissingLength"])

apply MetricJoin$table @suppress(["InputStringMissingLength"])

apply MetricMeasure$column @suppress(["InputStringMissingLength"])

apply MetricMeasure$filters @suppress(["InputCollectionMissingLength"])

apply MetricMeasure$joins @suppress(["InputCollectionMissingLength"])

apply MetricMeasure$name @suppress(["InputStringMissingLength"])

apply MetricMeasure$parameters @suppress(["InputCollectionMissingLength"])

apply MetricParameter$allowedValues @suppress(["InputCollectionMissingLength"])

apply MetricParameter$defaultValue @suppress(["InputStringMissingLength"])

apply MetricParameter$entityClass @suppress(["InputStringMissingLength"])

apply MetricParameter$maximum @suppress(["InputNumberMissingRange"])

apply MetricParameter$minimum @suppress(["InputNumberMissingRange"])

apply MetricParameter$name @suppress(["InputStringMissingLength"])

apply MetricReferenceList$member @suppress(["InputStringMissingLength"])

apply PresetBindingMap$key @suppress(["InputStringMissingLength"])

apply PresetBindingMap$value @suppress(["InputStringMissingLength"])

apply PresetMap$key @suppress(["InputStringMissingLength"])

apply PresetMap$value @suppress(["InputCollectionMissingLength"])

// ──────────────────────────────────────────────
// Constrained primitives
// ──────────────────────────────────────────────
/// Metric name: alphanumeric + underscores, 1-128 chars.
@pattern("^[a-zA-Z][a-zA-Z0-9_]{0,127}$")
@length(min: 1, max: 128)
string MetricName

/// Display-only label for a metric, shown to people alongside `name`. Nothing
/// resolves, matches or authorizes on it; terms a question should match belong
/// in `aiContext.synonyms`. Angle brackets and control characters are rejected,
/// the same as `NamespaceDisplayName` (a trailing LF passes this pattern, since
/// `$` matches before a final newline, and the server rejects it). The server
/// also NFC-normalizes the value and counts the 1-256 limit in code points after
/// normalization (a few characters, such as U+0958, become two code points in
/// NFC). It then rejects what the pattern cannot express portably:
/// - control characters (Cc), line and paragraph separators (Zl, Zp), lone
///   surrogates (Cs) and noncharacters;
/// - these format characters: U+00AD, U+180E, U+200B, U+202A-202E (bidi
///   embeddings and overrides), U+2060-206F (word joiner, invisible operators,
///   bidi isolates, deprecated format characters), U+FEFF, U+FFF9-FFFB,
///   U+1BCA0-1BCA3, U+1D173-1D17A and U+E0000-E007F (tags). ZWJ, ZWNJ, LRM,
///   RLM and ALM are allowed;
/// - a label with no visible base character (only whitespace, marks, format,
///   blank or unassigned characters).
/// The error names the first rejected code point. See
/// `coa_metrics.api.contract.check_metric_label`.
@pattern("^[^<>\\x00-\\x1F\\x7F]+$")
@length(min: 1, max: 256)
string MetricLabel

/// A governed object's id, as ListSegments and GetEvaluateCatalog return it: a ULID, or the identifier an
/// imported object kept. Letters, digits and underscores, 1-128 chars.
@pattern("^[A-Za-z0-9_]+$")
@length(min: 1, max: 128)
string GovernedObjectId

/// SQL expression. Must be a full SELECT statement (or set operation) —
/// e.g. "SELECT COUNT(*) AS total FROM orders". Bare aggregate fragments
/// like "COUNT(*)" are rejected: the serve-time SQL firewall only executes
/// top-level SELECT statements, and onboarding validates the same shape.
@length(min: 1, max: 10000)
string SqlExpression

/// Data source identifier reference.
@pattern("^[A-Za-z0-9._-]+$")
@length(min: 1, max: 128)
string DataSourceId

/// Source table name reference.
@length(min: 1, max: 256)
string SourceTableName

// ──────────────────────────────────────────────
// Enums
// ──────────────────────────────────────────────
/// SQL dialect identifier.
enum SqlDialect {
    /// PostgreSQL SQL dialect.
    POSTGRESQL

    /// Trino SQL dialect.
    TRINO

    /// Amazon Redshift SQL dialect.
    REDSHIFT

    /// Snowflake SQL dialect.
    SNOWFLAKE

    /// Databricks SQL dialect.
    DATABRICKS

    /// MySQL SQL dialect.
    MYSQL
}

/// Default time aggregation granularity for a metric.
enum TimeGrain {
    /// Daily granularity.
    DAY

    /// Weekly granularity.
    WEEK

    /// Monthly granularity.
    MONTH

    /// Quarterly granularity.
    QUARTER

    /// Yearly granularity.
    YEAR
}

/// Severity level attached to a validation warning.
enum WarningSeverity {
    /// Blocking issue: the metric is rejected at create/update. This includes
    /// SQL accepted by neither the persistence gate nor serve-time firewall,
    /// an unapproved source, and a provably absent declared source table.
    ERROR

    /// Warning-level issue; non-fatal but should be reviewed.
    WARNING

    /// Informational, non-blocking notice.
    INFO
}

// ──────────────────────────────────────────────
// Structures
// ──────────────────────────────────────────────
/// A single dialect + expression pair.
structure MetricDialect {
    @required
    dialect: SqlDialect

    @required
    expression: SqlExpression
}

@length(min: 1)
list MetricDialectList {
    member: MetricDialect
}

/// Expression container with multi-dialect support.
structure MetricExpression {
    /// Per-dialect SQL expressions for the metric.
    @required
    dialects: MetricDialectList
}

/// AI context for metric discoverability.
structure MetricAiContext {
    /// Alternative names the metric may be referred to by.
    @length(max: 1000)
    synonyms: SynonymList

    /// Free-text guidance for how to use or interpret the metric.
    @length(max: 10000)
    instructions: String

    /// Example questions or usages illustrating the metric.
    @length(max: 1000)
    examples: ExampleList
}

list SynonymList {
    @length(max: 2048)
    member: String
}

list ExampleList {
    @length(max: 4096)
    member: String
}

list OntologyConceptList {
    @length(max: 2048)
    member: String
}

/// Validation warning returned alongside successful create/update.
structure ValidationWarning {
    /// Name of the field the warning applies to.
    @required
    field: String

    /// Human-readable description of the warning.
    @required
    message: String

    @required
    severity: WarningSeverity
}

list ValidationWarningList {
    member: ValidationWarning
}

// ──────────────────────────────────────────────
// Fragment (parameterized) metrics
// ──────────────────────────────────────────────
// A fragment metric carries a typed member body (joins + filters) plus typed
// parameters, presets, dimensions, and measures. The composer renders one query
// from this structure at request time — no stored SQL string, so the same
// definition can target SQL now and SPARQL later. A stored metric is either raw
// SQL (`expression`) or a fragment. A request may carry both: the fragment wins
// (see CreateMetric).
/// A name inside a fragment body: a table, alias, column, parameter, measure or dimension.
@length(min: 1, max: 256)
string FragmentIdentifier

/// A literal inside a fragment body: a filter value, default, preset phrase or subject noun.
@length(max: 1000)
string FragmentText

/// Permitted values for an ENUM parameter.
@length(max: 1000)
list MetricAllowedValueList {
    member: FragmentText
}

/// Type of a metric parameter.
enum ParamType {
    /// Numeric value, optionally bounded by minimum/maximum.
    NUMBER

    /// One of a fixed set of allowed values.
    ENUM

    /// A relative or absolute time window.
    TIME_WINDOW

    /// A graph entity resolved from the A-Box.
    ENTITY
}

/// A typed, bounded parameter a caller fills at request time.
structure MetricParameter {
    /// Parameter name, referenced by filters and supplied by callers.
    @required
    name: FragmentIdentifier

    @required
    type: ParamType

    /// Value used when the caller supplies none, as a string the service coerces to
    /// `type` (e.g. "0.5" for a NUMBER parameter).
    defaultValue: FragmentText

    /// Lower bound for a NUMBER parameter.
    @range(min: -1000000000000000, max: 1000000000000000)
    minimum: Double

    /// Upper bound for a NUMBER parameter.
    @range(min: -1000000000000000, max: 1000000000000000)
    maximum: Double

    /// Permitted values for an ENUM parameter.
    allowedValues: MetricAllowedValueList

    /// For an ENTITY parameter: the A-Box class whose values fill it ("genre",
    /// "artist"). Lets the matcher bind a bare value to this metric by its class.
    entityClass: FragmentIdentifier

    /// For a cutoff parameter (an intensity threshold such as an affinity score): when the
    /// metric is denied without a qualifier ("doesn't use Netflix"), deny it at every level,
    /// so the excluded condition omits this parameter's filter. Leave unset when the default
    /// is part of what the metric means ("big spenders" = total above 100): then "not big
    /// spenders" keeps the cutoff.
    omitWhenNegated: Boolean
}

/// Typed parameters a metric declares.
@length(max: 20)
list MetricParameterList {
    member: MetricParameter
}

/// One equality in a join condition: left column = right column.
structure JoinOn {
    /// Left-hand column of the equality.
    @required
    left: FragmentIdentifier

    /// Right-hand column of the equality.
    @required
    right: FragmentIdentifier
}

/// Column equalities forming a join's ON condition.
@length(min: 1, max: 10)
list JoinOnList {
    member: JoinOn
}

/// A join's cardinality from the anchor member's side. Governs whether an additive
/// measure can be aggregated safely across the join (the fan/chasm trap).
enum JoinRelationship {
    /// One joined row per member.
    ONE_TO_ONE

    /// Many members share one joined row (a lookup); does not fan.
    MANY_TO_ONE

    /// Many joined rows per member; fans the member row out.
    ONE_TO_MANY
}

/// A join to another table, aliased, on one or more column equalities.
structure MetricJoin {
    /// Table to join to.
    @required
    table: FragmentIdentifier

    /// Alias the joined table is referenced by.
    @required
    alias: FragmentIdentifier

    /// Column equalities forming the ON condition.
    @required
    on: JoinOnList

    /// Cardinality; defaults to ONE_TO_MANY (an undeclared join is treated as fanning).
    relationship: JoinRelationship
}

/// Joins the member body (or a measure) needs.
@length(max: 20)
list MetricJoinList {
    member: MetricJoin
}

/// A filter comparison operator (dialect-agnostic; rendered per backend).
enum FilterOp {
    /// Equal to.
    EQ

    /// Not equal to.
    NE

    /// Greater than.
    GT

    /// Less than.
    LT

    /// Greater than or equal to.
    GTE

    /// Less than or equal to.
    LTE
}

/// A typed predicate: column OP a bound parameter or a literal. Exactly one of
/// `param` / `value` is set. No raw SQL — this is what keeps a metric
/// dialect-agnostic and injection-safe.
structure MetricFilter {
    /// Column being compared.
    @required
    column: FragmentIdentifier

    @required
    op: FilterOp

    /// Name of the parameter supplying the right-hand value.
    param: FragmentIdentifier

    /// A fixed right-hand literal (used instead of `param`), as a string the service
    /// coerces to the column's type.
    value: FragmentText
}

/// Predicates that make up the member body.
@length(max: 50)
list MetricFilterList {
    member: MetricFilter
}

/// A measure's aggregation.
enum MeasureAgg {
    /// Count of distinct members.
    COUNT

    /// Sum of a numeric column.
    SUM

    /// Average of a numeric column.
    AVG

    /// Minimum of a column.
    MIN

    /// Maximum of a column.
    MAX
}

/// A typed aggregation over the member body.
structure MetricMeasure {
    /// Measure name, referenced by a request.
    @required
    name: FragmentIdentifier

    @required
    agg: MeasureAgg

    /// Extra tables the measure needs beyond the member body.
    joins: MetricJoinList

    /// Column to aggregate; required for SUM/AVG/MIN/MAX, ignored for COUNT.
    column: FragmentIdentifier

    /// Parameters the measure declares.
    parameters: MetricParameterList

    /// Predicates that scope the aggregate — rendered as `agg(CASE WHEN ... THEN col END)`
    /// so the measure only counts matching rows (e.g. SUM(amount) of returned orders).
    filters: MetricFilterList
}

/// Measures a metric exposes.
@length(max: 20)
list MetricMeasureList {
    member: MetricMeasure
}

/// Values bound to parameters by a preset phrase. Each value is a string the
/// service coerces to the target parameter's declared type.
@length(max: 20)
map PresetBindingMap {
    key: FragmentIdentifier
    value: FragmentText
}

/// Preset phrase -> parameter bindings, e.g. "fanatics" -> {threshold: 0.8}.
@length(max: 200)
map PresetMap {
    key: FragmentText
    value: PresetBindingMap
}

/// Dimension name -> column it groups by.
@length(max: 100)
map DimensionMap {
    key: FragmentIdentifier
    value: FragmentIdentifier
}

/// Dimension name -> the join that reaches its column when it lives on a joined fact
/// table rather than the member row (e.g. "studio_city" -> the workouts join).
@length(max: 100)
map DimensionJoinMap {
    key: FragmentIdentifier
    value: MetricJoin
}

/// Plain string list used for member-space subject nouns and numeric-dimension names.
@length(max: 100)
list FragmentStringList {
    member: FragmentText
}

/// A parameterized member body plus its inputs. Present only on fragment metrics.
/// A stored metric is either raw SQL (`expression`) or a fragment. A request may carry both: the fragment wins
/// (see CreateMetric).
structure FragmentSpec {
    /// The member identifier, e.g. "m.id"; the alias is the part before the dot.
    @required
    memberKey: FragmentIdentifier

    /// Joins the member body needs.
    joins: MetricJoinList

    filters: MetricFilterList

    parameters: MetricParameterList

    presets: PresetMap

    /// Member-level dimensions (name -> column) available to group by.
    dimensions: DimensionMap

    /// Dimensions whose column lives on a joined fact table (name -> the join to reach it).
    dimensionJoins: DimensionJoinMap

    /// What this customer calls its members ("subscribers", "viewers") — subject nouns the
    /// matcher recognises in addition to the generic ones.
    subject: FragmentStringList

    /// Dimension names that accept numeric ranges ("age"), so "under 25" binds to them.
    numeric: FragmentStringList

    measures: MetricMeasureList
}

/// Full metric definition.
structure MetricDefinition {
    /// Server-assigned unique identifier.
    metricId: String

    /// Namespace this metric belongs to.
    namespaceId: Uuid

    @required
    name: MetricName

    /// Display-only label for the metric. Absent when the metric has none.
    label: MetricLabel

    /// Human-readable description of what the metric measures.
    @required
    description: String

    @required
    expression: MetricExpression

    @required
    dataSourceId: DataSourceId

    @required
    sourceTable: SourceTableName

    defaultTimeGrain: TimeGrain

    /// Unit of measure for the metric value (e.g. "USD", "count").
    unit: String

    /// Data type of the value the metric returns (e.g. "integer", "decimal").
    returnType: String

    aiContext: MetricAiContext

    /// Ontology concept URIs this metric is associated with.
    ontologyConcepts: OntologyConceptList

    /// Set by server — principal who created/updated the metric.
    definedBy: String

    /// Set by server — date the metric became effective.
    effectiveFrom: String
}

list MetricDefinitionList {
    member: MetricDefinition
}

/// Which members a metric read answers and which kinds a read or delete reaches. Absent: both members, `metrics`
/// (or `metric`) for raw SQL metrics in the `MetricDefinition` shape and `models` (or `model`) for every kind; a read or delete
/// reaches every kind.
enum MetricView {
    /// v0.3.11: the `MetricDefinition` shape only, raw SQL metrics only. A metric of any other kind is not found, and a delete
    /// leaves it.
    METRICS = "metrics"

    /// Every kind of metric, as `Metric` only.
    MODELS = "models"

    /// Accepted as `models`.
    @deprecated(message: "Use `models`.", since: "0.4.0")
    MODEL = "model"
}

/// A metric's kind: `raw` runs its SQL or SPARQL text as written; `fragment` is a parameterized member set over one
/// table; `aggregate` is one `{agg, field}` over a dataset.
enum MetricKind {
    /// SQL dialect statements or one SPARQL query, run as written.
    RAW = "raw"

    /// A fragment: parameters, joins, filters and measures over one table of one source.
    FRAGMENT = "fragment"

    /// One aggregate over a dataset's field.
    AGGREGATE = "aggregate"
}

/// A metric of any kind, as the `models` member of a read answers it. Exactly one body member (`sql`, `sparql`, `fragment` or
/// `aggregate`) is set. Schema the caller may not see is withheld inside it, and the body member stays: SQL text,
/// tables, fragment specs, datasets and fields need `viewSource`; SPARQL text and ontology concepts need
/// `viewOntology`.
structure Metric {
    /// The stable id: never reused, the same before and after a metric-store metric is adopted.
    @required
    metricId: String

    @required
    name: MetricName

    /// Display-only label for the metric. Absent when the metric has none.
    label: MetricLabel

    /// Human-readable description of what the metric measures.
    description: String

    @required
    kind: MetricKind

    /// Unit of measure for the metric value (e.g. "USD", "count").
    unit: String

    /// Data type of the value the metric returns (e.g. "integer", "decimal").
    returnType: String

    defaultTimeGrain: TimeGrain

    aiContext: MetricAiContext

    /// Ontology concept URIs this metric is associated with.
    ontologyConcepts: OntologyConceptList

    /// Set by server — principal who created the metric.
    definedBy: String

    /// Set by server — date the metric became effective.
    effectiveFrom: String

    /// The metric's current revision.
    @required
    revision: Integer

    /// A raw SQL body: dialect statements on one table of one source.
    sql: MetricSqlBody

    /// A raw SPARQL body: one query on one graph source.
    sparql: MetricSparqlBody

    /// A fragment body: the same FragmentSpec CreateMetric takes, on one table of one source.
    fragment: MetricFragmentBody

    /// One aggregate over a field of a governed dataset.
    aggregate: MetricAggregateBody
}

list MetricList {
    member: Metric
}

/// A raw SQL metric's body. `expression` and `sourceTable` are withheld without `viewSource`.
structure MetricSqlBody {
    expression: MetricExpression

    @required
    dataSourceId: DataSourceId

    sourceTable: SourceTableName
}

/// A raw SPARQL metric's body. `query` is withheld without `viewOntology`.
structure MetricSparqlBody {
    /// The SPARQL SELECT query, run as written.
    query: String

    @required
    dataSourceId: DataSourceId
}

/// A fragment metric's body. `spec` and `sourceTable` are withheld without `viewSource`.
structure MetricFragmentBody {
    spec: FragmentSpec

    @required
    dataSourceId: DataSourceId

    sourceTable: SourceTableName
}

/// An aggregate metric's body: `measure` over its base `dataset`, with segment filters.
structure MetricAggregateBody {
    /// The base dataset; withheld from a caller without `viewSource`, as `field` and `allowedDimensions` are.
    dataset: String

    @required
    measure: MetricAggregateMeasure

    /// Definition-time segment filters, each a segment and its bound values.
    filters: AggregateFilterList

    /// Fields (`dataset.field`) a call may group by.
    allowedDimensions: MetricFieldList
}

/// One aggregate function over one field (`dataset.field`).
structure MetricAggregateMeasure {
    /// COUNT, COUNT_DISTINCT, SUM, AVG, MIN or MAX.
    @required
    agg: String

    /// The field (`dataset.field`); withheld from a caller without the schema right.
    field: String
}

list AggregateFilterList {
    member: AggregateFilter
}

/// A segment and the values its parameters are bound to.
structure AggregateFilter {
    /// The segment's id.
    @required
    segment: String

    /// Each segment parameter's bound value, as text.
    values: AggregateFilterValues
}

map AggregateFilterValues {
    key: String
    value: String
}

list MetricFieldList {
    member: String
}

// ──────────────────────────────────────────────
// CreateMetric
// ──────────────────────────────────────────────
/// Create a new metric definition in a namespace.
@idempotent
@http(method: "POST", uri: "/namespaces/{namespaceId}/metrics", code: 201)
operation CreateMetric {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        name: MetricName

        /// Display-only label for the metric. Omit (or send null) for no label.
        label: MetricLabel

        /// Human-readable description of what the metric measures.
        @required
        @length(max: 10000)
        description: String

        /// A raw SQL metric's body: its full statements, one per dialect. Send this or `fragment`; a fragment
        /// metric is written with `fragment` alone and has no SQL form. When `fragment` is also sent, the fragment
        /// defines the metric and this expression is ignored, with an `expression_ignored` warning. A body with
        /// neither is refused (`schema_validation`, field `metric.body-shape`).
        expression: MetricExpression

        @required
        dataSourceId: DataSourceId

        @required
        sourceTable: SourceTableName

        defaultTimeGrain: TimeGrain

        /// Unit of measure for the metric value (e.g. "USD", "count").
        @length(max: 1024)
        unit: String

        /// Data type of the value the metric returns (e.g. "integer", "decimal").
        @length(max: 1024)
        returnType: String

        aiContext: MetricAiContext

        /// Ontology concept URIs this metric is associated with.
        @length(max: 1000)
        ontologyConcepts: OntologyConceptList

        /// Parameterized member body. When it is present it defines the metric, and any `expression` beside it is
        /// ignored (warning `expression_ignored`).
        fragment: FragmentSpec

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original result instead of creating
        /// a duplicate; reusing the token with different parameters is rejected with
        /// ConflictError (409).
        @idempotencyToken
        clientToken: ClientToken
    }

    output: CreateMetricOutput

    errors: [
        ValidationError
        ConflictError
        AccessDeniedError
        NotFoundError
    ]
}

/// Result of creating a metric, including the persisted definition and any warnings.
structure CreateMetricOutput {
    /// The written metric in the `MetricDefinition` shape, when the body was raw SQL (`expression`): byte for byte what v0.3.11
    /// answers. Absent for any other kind.
    metric: MetricDefinition

    /// The written metric as `GET ...?view=models` reads it, when the body was any other kind (`fragment`).
    /// Absent for a raw SQL metric: exactly one of `metric` and `model` is present.
    model: Metric

    /// Non-fatal validation warnings raised during creation.
    warnings: ValidationWarningList
}

// ──────────────────────────────────────────────
// GetMetric
// ──────────────────────────────────────────────
/// Retrieve a single metric definition by name.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/metrics/{name}")
operation GetMetric {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        name: MetricName

        /// `metrics`: the `MetricDefinition` shape, raw SQL metrics only (v0.3.11). `models`: `Metric` only, every kind. Absent: both
        /// members, every kind.
        @httpQuery("view")
        view: MetricView
    }

    output: GetMetricOutput

    errors: [
        NotFoundError
        AccessDeniedError
    ]
}

/// Result of retrieving a single metric definition. Without `view`, `model` for every kind and also `metric` for a raw
/// SQL metric. With `view=metrics`, `metric` only, as v0.3.11: a metric of another kind is `NotFoundError`. With
/// `view=models`, `model` only.
structure GetMetricOutput {
    /// A raw SQL metric in the `MetricDefinition` shape, byte for byte as v0.3.11 answers it. Absent for any other kind and with
    /// `view=models`.
    metric: MetricDefinition

    /// The metric of any kind, raw SQL included, as `Metric`. Absent with `view=metrics`.
    model: Metric
}

// ──────────────────────────────────────────────
// ListMetrics
// ──────────────────────────────────────────────
/// List metric definitions in a namespace, optionally filtered by data source or source table.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/metrics")
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "models")
operation ListMetrics {
    input := with [PaginatedInput] {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Pagination token from a previous response; omit for the first page.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of metrics to return in one page. For compatibility
        /// with existing callers that page with larger values, the server
        /// reduces a value above 200 to 200 rather than rejecting it.
        @httpQuery("maxResults")
        @range(min: 1, max: 200)
        maxResults: Integer

        @httpQuery("dataSourceId")
        dataSourceId: DataSourceId

        @httpQuery("sourceTable")
        sourceTable: SourceTableName

        /// `metrics`: the `MetricDefinition` shape, raw SQL metrics only (v0.3.11). `models`: `Metric` only, every kind. Absent: both
        /// members, every kind.
        @httpQuery("view")
        view: MetricView
    }

    output: ListMetricsOutput

    errors: [
        AccessDeniedError
    ]
}

/// Paginated list of metric definitions. Without `view`, one page of every kind sorted by name: all of them in
/// `models` and the raw SQL ones among them in `metrics`, so a page can hold fewer raw SQL metrics than `maxResults`
/// (following `nextToken` still lists every one). With `view=metrics`, `metrics` only, paged as v0.3.11. With
/// `view=models`, `models` only. A `nextToken` is accepted only under the view that issued it; an offset token from
/// `view=metrics` (or v0.3.11) sent without `view` pages on as `view=metrics`.
structure ListMetricsOutput with [PaginatedOutput] {
    /// The raw SQL metrics of the page, in the `MetricDefinition` shape, byte for byte as v0.3.11 answers them; no other kind is
    /// listed here. Absent with `view=models`.
    metrics: MetricDefinitionList

    /// Every kind of metric, raw SQL included, sorted by name. Absent with `view=metrics`.
    models: MetricList
}

// ──────────────────────────────────────────────
// UpdateMetric
// ──────────────────────────────────────────────
/// Replace an existing metric definition. A body with no `fragment` over a stored fragment metric would turn it into
/// a raw SQL metric: without `view=models` that is refused with ConflictError `kind_mismatch`, and nothing changes.
@idempotent
@http(method: "PUT", uri: "/namespaces/{namespaceId}/metrics/{name}")
operation UpdateMetric {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        name: MetricName

        /// `models` (or its alias `model`): the caller knows metrics have kinds, so a body with an `expression` and no
        /// `fragment` over a stored fragment metric converts it to raw SQL, with a `raw_sql_conversion` warning.
        /// Absent or `metrics`: that body is refused with ConflictError `kind_mismatch`. The answer is the same
        /// with or without a view.
        @httpQuery("view")
        view: MetricView

        /// Display-only label for the metric. This is a full replace: omitting it
        /// (or sending null) clears an existing label.
        label: MetricLabel

        /// Human-readable description of what the metric measures.
        @required
        @length(max: 10000)
        description: String

        /// A raw SQL metric's body: its full statements, one per dialect. Send this or `fragment`; a fragment
        /// metric is written with `fragment` alone and has no SQL form. When `fragment` is also sent, the fragment
        /// defines the metric and this expression is ignored, with an `expression_ignored` warning. A body with
        /// neither is refused (`schema_validation`, field `metric.body-shape`).
        expression: MetricExpression

        @required
        dataSourceId: DataSourceId

        @required
        sourceTable: SourceTableName

        defaultTimeGrain: TimeGrain

        /// Unit of measure for the metric value (e.g. "USD", "count").
        @length(max: 1024)
        unit: String

        /// Data type of the value the metric returns (e.g. "integer", "decimal").
        @length(max: 1024)
        returnType: String

        aiContext: MetricAiContext

        /// Ontology concept URIs this metric is associated with.
        @length(max: 1000)
        ontologyConcepts: OntologyConceptList

        /// Parameterized member body. When it is present it defines the metric, and any `expression` beside it is
        /// ignored (warning `expression_ignored`).
        fragment: FragmentSpec
    }

    output: UpdateMetricOutput

    errors: [
        ValidationError
        NotFoundError
        ConflictError
        AccessDeniedError
    ]
}

/// Result of updating a metric, including the updated definition and any warnings.
structure UpdateMetricOutput {
    /// The written metric in the `MetricDefinition` shape, when the body was raw SQL (`expression`): byte for byte what v0.3.11
    /// answers. Absent for any other kind.
    metric: MetricDefinition

    /// The written metric as `GET ...?view=models` reads it, when the body was any other kind (`fragment`).
    /// Absent for a raw SQL metric: exactly one of `metric` and `model` is present.
    model: Metric

    /// Non-fatal validation warnings raised during the update.
    warnings: ValidationWarningList
}

// ──────────────────────────────────────────────
// DeleteMetric
// ──────────────────────────────────────────────
/// Delete a single metric by name. Without `view`, and with `view=models`, a metric of any kind is
/// deleted. With `view=metrics`, only a raw SQL metric is deleted, as v0.3.11: a metric of another
/// kind is NotFoundError, and nothing is deleted. Refused with ConflictError (409, code `in_use`) while another governed object still
/// references it; nothing is deleted then. A metric the caller's allowedMetrics grant does not
/// name is NotFoundError, as a missing one.
@idempotent
@http(method: "DELETE", uri: "/namespaces/{namespaceId}/metrics/{name}", code: 204)
operation DeleteMetric {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        name: MetricName

        /// `metrics`: the `MetricDefinition` shape, raw SQL metrics only (v0.3.11). `models`: `Metric` only, every kind. Absent: both
        /// members, every kind.
        @httpQuery("view")
        view: MetricView
    }

    errors: [
        NotFoundError
        ConflictError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

// ──────────────────────────────────────────────
// ValidateMetric
// ──────────────────────────────────────────────
/// Validate a metric definition without persisting it. ERROR findings predict
/// create/update rejection; INFO findings are advisory.
///
/// Takes no `clientToken`: nothing is persisted, so a retry simply validates again.
@http(method: "POST", uri: "/namespaces/{namespaceId}/metrics/validate")
operation ValidateMetric {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        name: MetricName

        /// Display-only label for the metric. Omit (or send null) for no label.
        label: MetricLabel

        /// Human-readable description of what the metric measures.
        @required
        @length(max: 10000)
        description: String

        /// A raw SQL metric's body: its full statements, one per dialect. Send this or `fragment`; a fragment
        /// metric is written with `fragment` alone and has no SQL form. When `fragment` is also sent, the fragment
        /// defines the metric and this expression is ignored, with an `expression_ignored` warning. A body with
        /// neither is refused (`schema_validation`, field `metric.body-shape`).
        expression: MetricExpression

        @required
        dataSourceId: DataSourceId

        @required
        sourceTable: SourceTableName

        defaultTimeGrain: TimeGrain

        /// Unit of measure for the metric value (e.g. "USD", "count").
        @length(max: 1024)
        unit: String

        /// Data type of the value the metric returns (e.g. "integer", "decimal").
        @length(max: 1024)
        returnType: String

        aiContext: MetricAiContext

        /// Ontology concept URIs this metric is associated with.
        @length(max: 1000)
        ontologyConcepts: OntologyConceptList

        /// Parameterized member body. When it is present it defines the metric, and any `expression` beside it is
        /// ignored (warning `expression_ignored`).
        fragment: FragmentSpec
    }

    output: ValidateMetricOutput

    errors: [
        ValidationError
        AccessDeniedError
    ]
}

/// Result of validating a metric definition, listing blocking and advisory findings.
structure ValidateMetricOutput {
    /// Validation findings. Severity ERROR predicts create/update rejection;
    /// INFO is advisory.
    @required
    warnings: ValidationWarningList
}

/// The members of one structured call over a namespace's governed metrics: what EvaluateMetrics answers and
/// CompileMetrics compiles. Shared, so the two operations always take the same call.
@mixin
structure EvaluateCall {
    /// Governed entity whose members the call reads, by entity name.
    @required
    entity: String

    /// Segments that select the members, each with its bound parameters: one flat group of at
    /// most the server's segment limit (8 by default, configurable). Beyond it the call is
    /// refused `unsupported_composition` (a profile limit) with 0 answer executions.
    segments: EvaluateSegmentList

    /// Metrics to evaluate, by metric name. Omit with `read: count` to count members.
    metrics: MetricReferenceList

    /// A read other than metric evaluation: `count` (a member count) or `members` (the members).
    read: EvaluateRead

    /// Fields to group by, each optionally at a time grain.
    groupBy: EvaluateGroupByList

    /// Query-time filters on fields the metric declares filterable.
    filters: EvaluateFilterList

    /// Time range over the metric's time dimension.
    timeRange: EvaluateTimeRange

    /// Reserved. Declared so a caller can see it; refused until it is served.
    orderBy: EvaluateOrderByList

    /// Reserved. Declared so a caller can see it; refused until it is served.
    limit: Integer

    /// The most members a `members` read returns; more is refused, never truncated silently.
    maxMembers: Integer

    /// Metric name to the revision the caller read; a different current revision
    /// refuses `revision_mismatch` with 0 answer executions.
    expectedMetricRevisions: EvaluateRevisionMap

    /// How the segments combine: `AND` (every segment, the default) or `OR` (any segment).
    /// Each segment only selects members; filters are always AND-ed outside the group.
    segmentLogic: EvaluateSegmentLogic

    /// Bracketed groups of segments: each group combines its own segments with its own logic,
    /// and `segmentLogic` combines the call's segments and its groups. One level only. A group needs
    /// at least two segments and a logic other than the call's, beside at least one other segment or
    /// group; the segment limit counts every segment. Refused `unsupported_feature` with 0 answer
    /// executions until the answering route serves groups.
    segmentGroups: EvaluateSegmentGroupList
}

// ──────────────────────────────────────────────
// EvaluateMetrics
// ──────────────────────────────────────────────
/// Evaluate governed metrics over one entity's members in a single structured
/// call (Tier 1). The call names only declared objects; anything else is
/// refused with a typed code, and a refused call never falls back to another
/// tier. Values are exact: decimals travel as strings, never floats.
/// On a graph source, a metric filtered by a segment is evaluated with that segment ANDed with the call's. The
/// segment must select the call's entity, and the call's entity must be the graph source's member entity
/// (`incompatible_member`). A filtered metric can't be named beside a differently filtered metric, or with
/// top-level segments or segment groups the call ORs (`unsupported_capability`). The filter's segment counts
/// toward the call's segment limit (8 unless the deployment sets another), so the call itself can name one fewer;
/// and a call that only excludes segments is refused for a filtered metric as for any other, although the
/// filter's segment includes members.
@http(method: "POST", uri: "/namespaces/{namespaceId}/evaluate-metrics")
operation EvaluateMetrics {
    input := with [EvaluateCall] {
        @required
        @httpLabel
        namespaceId: Uuid

        /// The caller's time budget in milliseconds. The REST integration timeout defaults to
        /// 29,000 ms and can be configured up to 120,000 ms. A caller can narrow that budget.
        /// One deadline covers grant resolution, compilation, transport and decoding. A missing
        /// caller identity is refused with HTTP 403. If the deadline expires before the service
        /// can resolve an identified caller's grant, it returns HTTP 503. After grant resolution,
        /// a budget spent before submission is refused `deadline_exhausted` with 0 answer executions.
        timeoutMs: Integer
    }

    output: EvaluateMetricsOutput

    errors: [
        ValidationError
        NotFoundError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

/// The answer to an EvaluateMetrics call, or its typed refusal.
structure EvaluateMetricsOutput {
    /// `ok` with a value or groups, or `refused` with a code.
    @required
    status: EvaluateStatus

    /// The refusal code when `status` is `refused`, e.g. `undeclared_field`.
    code: String

    /// For some refusals, e.g. `graph_source_unusable`: a plain-English reason that names the source and the fix.
    /// Optional; a client that does not read it still has `code`.
    message: String

    /// The ungrouped value: a decimal string, an integer count (a string
    /// beyond 2^53 - 1), or an average `{avg, sum, count}`.
    value: Document

    /// The grouped values, one per group key.
    groups: EvaluateGroupList

    /// True when a member falls in more than one group.
    overlap: Boolean

    /// The time grain the answer is bucketed at, when grouped by time.
    grain: String

    /// The half-open time range the answer covers, after relative periods resolve.
    resolvedRange: EvaluateResolvedRange

    /// How many queries were executed to answer (0 when refused before execution).
    @required
    answerExecutions: Integer

    /// The compiled statement that answered, for inspection, when the backend reports it.
    query: String

    /// For a profile-limit refusal (`unsupported_read`, `unsupported_composition`): the
    /// version of the profile that imposed the limit. A later profile may serve the call.
    profileVersion: String

    /// For a `timeout` refusal: `observed` when the engine confirmed the remote statement
    /// was cancelled, otherwise `unproven`.
    remoteCancellation: String

    /// The selected members, for a `members` read.
    members: EvaluateMemberList

    /// For a measure read: the columns of `rows`, the dimension first when grouped, then the measure.
    /// Absent on a `members` or `count` read, whose shape is unchanged.
    columns: EvaluateColumnList

    /// For a measure read: one row per answer (per group when grouped), its cells in `columns`' order and types,
    /// decimals as exact decimal strings and counts as integers (strings beyond 2^53 - 1), as in `value`.
    rows: EvaluateRowList

    /// Advisory notes on an answered call; the answer is unchanged. `shadowed_metric`: the metric store also holds a
    /// metric of a named metric's name (a pair an earlier build could store), and GetMetric shows that copy.
    warnings: EvaluateWarningList
}

/// Advisory notes on an EvaluateMetrics answer or its metric catalog.
list EvaluateWarningList {
    member: EvaluateWarning
}

/// One advisory note: its code, the metric it is about, and a plain-English message.
structure EvaluateWarning {
    /// The note's code, for example `shadowed_metric`.
    @required
    code: String

    /// The name of the metric the note is about, as the call named it.
    @required
    metric: String

    /// A plain-English sentence saying what the note means for the caller.
    @required
    message: String
}

/// The columns of a measure read's rows.
list EvaluateColumnList {
    member: EvaluateColumn
}

/// One column of a measure read's rows.
structure EvaluateColumn {
    /// The metric's name, or the grouped dimension's `dataset.field`.
    @required
    name: String

    /// `dimension` or `measure`.
    @required
    role: String

    /// The cells' datatype: the dimension field's governed datatype, or for the measure `decimal`, `integer`,
    /// another governed datatype for MIN and MAX, or `average` (an `{avg, sum, count}` cell).
    @required
    datatype: String
}

/// The rows of a measure read.
list EvaluateRowList {
    member: EvaluateRow
}

/// One row: its cells in the columns' order.
list EvaluateRow {
    member: Document
}

/// How the segments of one call combine. The values are case-sensitive: "and" and "or" are refused
/// `not_in_enum`.
enum EvaluateSegmentLogic {
    /// A member must be in every segment.
    AND = "AND"

    /// A member must be in at least one segment.
    OR = "OR"
}

/// Whether an EvaluateMetrics call was answered or refused.
enum EvaluateStatus {
    /// The call was answered.
    OK = "ok"

    /// The call was refused with a typed code.
    REFUSED = "refused"
}

/// A read EvaluateMetrics serves besides metric evaluation.
enum EvaluateRead {
    /// Count the selected members.
    COUNT = "count"

    /// List the selected members.
    MEMBERS = "members"
}

/// The members a `members` read returns: identities (an IRI, or a key value).
list EvaluateMemberList {
    member: Document
}

/// Metric names named by a call.
list MetricReferenceList {
    member: String
}

/// Segments named by a call.
list EvaluateSegmentList {
    member: EvaluateSegment
}

/// Bracketed groups of segments of a call.
list EvaluateSegmentGroupList {
    member: EvaluateSegmentGroup
}

/// One bracketed group: at least two segments, combined by a logic other than the call's own. An excluded
/// segment needs an `AND` group with a positive segment, as in the call.
structure EvaluateSegmentGroup {
    /// How this group's segments combine: `AND` or `OR`.
    @required
    logic: EvaluateSegmentLogic

    /// The group's segments; a segment here takes the same members as one of the call's.
    @required
    segments: EvaluateSegmentList
}

/// One segment of a call and the values bound to its parameters.
structure EvaluateSegment {
    /// Segment id, or its name when no other segment shares it.
    @required
    segment: String

    /// A preset of the segment that binds some parameters.
    preset: String

    /// Parameter name to value; each value is a single string or number.
    params: EvaluateParamMap

    /// `include` (the default) or `exclude`: an excluded segment removes its members. Exclusion is
    /// served only when `segmentLogic` is `AND` and at least one segment is included; otherwise
    /// the call is refused `unsupported_feature` with 0 answer executions.
    polarity: String

    /// The segment revision the caller read (e.g. from GetSegment); a different current
    /// revision refuses `revision_mismatch` with 0 answer executions.
    expectedRevision: Integer
}

/// Object name to the revision a caller expects it to be at.
map EvaluateRevisionMap {
    key: String
    value: Integer
}

/// Parameter name to a single string or number value.
map EvaluateParamMap {
    key: String
    value: Document
}

/// Group-by entries of a call.
list EvaluateGroupByList {
    member: EvaluateGroupBy
}

/// One group-by entry: a field, and a grain when the field is a time field.
structure EvaluateGroupBy {
    /// Field reference, `dataset.field`.
    @required
    field: String

    grain: TimeGrain
}

/// Query-time filters of a call.
list EvaluateFilterList {
    member: EvaluateFilter
}

/// One query-time filter (Cube's idiom): `dimension operator values`.
///
/// `equals` with several values means any of them (IN), `notEquals` none of them (NOT IN), and
/// `gt`, `gte`, `lt` and `lte` take exactly one value. `notEquals` never matches a member that has no
/// value for the field. The list holds 1 to 50 values, counted as submitted: `[5, 5]` is two values,
/// and 51 copies of one value are refused. The checks run in this order on every layer, each
/// step across all of a call's filters before the next, by one shared validator:
/// 1. shape (an empty list, a non-list, a nested list, a null value, an operator that is a list or an object:
///    `invalid_shape`);
/// 2. field (an undeclared or non-filterable dimension: `undeclared_filter`, whatever the value);
/// 3. operator (a non-string: `invalid_type`; any other string: `not_in_enum`; a comparison with other than
///    one value: `invalid_shape`; more than 50 values: `unsupported_composition`), each of the three across all
///    filters before the next;
/// 4. each value's type against the field's datatype, with no coercion (`"5"` is not 5, `2.0` is no integer,
///    booleans take only JSON true and false, NaN and infinities are refused, a date or time must parse as its
///    field's type, a decimal takes at most the field's declared scale: `invalid_type`);
/// 5. the field's `allowedValues`, when it declares them (`not_in_enum`); numbers compare by value, as exact
///    decimals, so `100.00` is the allowed `100`.
/// So a later filter's undeclared dimension is refused before an earlier filter's value type, and a filter-only
/// read whose dimension is undeclared is `undeclared_filter`.
/// The request's shape, its metric and entity, and its segments are checked before any filter, and a field
/// is filterable only when declared so, entity dimension or not. The legacy form `field op value` (op exactly
/// `eq`..`lte`, case-sensitive) is still accepted as one
/// value; a filter that mixes the two forms is `invalid_shape`, and an unknown member `undeclared_field`.
/// Filters are AND-ed outside the segment group; OR across fields is not served. A count or members read
/// may name no segment when a filter is on the entity's own dimensions; with neither segments nor filters
/// it is `unsupported_composition`.
structure EvaluateFilter {
    /// Field reference, `dataset.field`; it must be declared filterable and, when the metric lists
    /// `allowedFilters`, be in that list (otherwise `undeclared_filter`).
    dimension: String

    operator: EvaluateFilterOperator

    /// 1 to 50 strings, numbers or booleans, each of the field's declared type with no conversion. Dates and times
    /// are text in ISO 8601's extended form: a `date` field takes `YYYY-MM-DD`; a `dateTime` field an RFC 3339
    /// date-time with NO offset (its stored local time, e.g. `2026-04-01T10:00:00`); a `dateTimeStamp` field one
    /// WITH an offset (`Z` or `+hh:mm`). Anything else is `invalid_type`.
    values: EvaluateFilterValueList

    /// Legacy form: the field reference, `dataset.field`.
    field: String

    /// Legacy form: the comparison.
    op: EvaluateFilterOp

    /// Legacy form: a single string or number.
    value: Document
}

/// A filter's comparison. Case-sensitive; anything else is `not_in_enum`.
enum EvaluateFilterOperator {
    /// Equal to any of the values.
    EQUALS = "equals"

    /// Equal to none of the values.
    NOT_EQUALS = "notEquals"

    /// Greater than the one value.
    GT = "gt"

    /// Greater than or equal to the one value.
    GTE = "gte"

    /// Less than the one value.
    LT = "lt"

    /// Less than or equal to the one value.
    LTE = "lte"
}

/// A filter's values.
list EvaluateFilterValueList {
    member: Document
}

/// A filter comparison in the legacy form.
enum EvaluateFilterOp {
    /// Equal.
    EQ = "eq"

    /// Not equal.
    NE = "ne"

    /// Greater than.
    GT = "gt"

    /// Less than.
    LT = "lt"

    /// Greater than or equal.
    GTE = "gte"

    /// Less than or equal.
    LTE = "lte"
}

/// A time range: an explicit `[start, end)`, or a relative period.
structure EvaluateTimeRange {
    /// Inclusive start, an ISO 8601 date or date-time.
    start: String

    /// Exclusive end, an ISO 8601 date or date-time.
    end: String

    /// A relative period, e.g. `LAST_MONTH`.
    period: String

    /// The period a relative comparison is taken against.
    basePeriod: String

    /// The reference instant relative periods resolve from.
    reference: String

    /// The calendar relative periods use.
    calendar: String
}

/// Reserved ordering entries.
list EvaluateOrderByList {
    member: String
}

/// Grouped values of an answer.
list EvaluateGroupList {
    member: EvaluateGroup
}

/// One group of an answer.
structure EvaluateGroup {
    /// The group key: a value, or one value per group-by entry.
    @required
    key: Document

    /// The group's value: a decimal string, an integer count, or an average.
    @required
    value: Document
}

/// The half-open range an answer covers.
structure EvaluateResolvedRange {
    /// Inclusive start.
    @required
    start: String

    /// Exclusive end.
    @required
    end: String
}

// ──────────────────────────────────────────────
// CompileMetrics
// ──────────────────────────────────────────────
/// Compile one EvaluateMetrics call to the statement it would run, without running it: the SQL on a SQL source,
/// the SPARQL on a graph source. The call is authorized, validated, bound, compiled and passed through the query
/// firewall exactly as EvaluateMetrics does it, so the statement returned is the one EvaluateMetrics hands to its
/// query engine (whose connection to the source runs it in the source's own dialect), and a call EvaluateMetrics
/// refuses before execution is refused here with the same code. Nothing is executed, so it
/// takes no `timeoutMs`. Reads the caller may make with EvaluateMetrics only: a metric outside the caller's
/// allowedMetrics grant is refused as an unknown one.
///
/// Takes no `clientToken`: nothing is persisted, so a retry simply compiles again.
@http(method: "POST", uri: "/namespaces/{namespaceId}/evaluate-metrics/compile")
operation CompileMetrics {
    input := with [EvaluateCall] {
        @required
        @httpLabel
        namespaceId: Uuid
    }

    output: CompileMetricsOutput

    errors: [
        ValidationError
        NotFoundError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

/// The statement an EvaluateMetrics call would run, or the typed refusal it gets before execution.
structure CompileMetricsOutput {
    /// `ok` with the statement, or `refused` with a code.
    @required
    status: EvaluateStatus

    /// The refusal code when `status` is `refused`, the one EvaluateMetrics returns for the same call.
    code: String

    /// For some refusals, e.g. `graph_source_unusable`: a plain-English reason that names the source and the fix.
    message: String

    /// For a profile-limit refusal (`unsupported_read`, `unsupported_composition`): the version of the profile that
    /// imposed the limit.
    profileVersion: String

    /// The statement's language, when `status` is `ok`.
    language: CompiledQueryLanguage

    /// The SQL dialect the statement is rendered in, on a SQL source (e.g. `POSTGRESQL`, `TRINO`).
    dialect: String

    /// The data source the statement would run on, on a SQL source.
    dataSourceId: DataSourceId

    /// The compiled statement, when `status` is `ok`: the statement EvaluateMetrics hands to its query engine.
    query: String

    /// Advisory notes, as on EvaluateMetrics (`shadowed_metric`).
    warnings: EvaluateWarningList
}

/// The language of a compiled statement.
enum CompiledQueryLanguage {
    /// SQL, run on the entity's SQL data source.
    SQL = "SQL"

    /// SPARQL, run on the entity's graph source.
    SPARQL = "SPARQL"
}

// ──────────────────────────────────────────────
// BulkDeleteMetrics
// ──────────────────────────────────────────────
/// Delete multiple metrics by name list or filter criteria.
/// Returns the count of metrics deleted. Without `view`, and with `view=models`, metrics of every
/// kind are deleted; with `view=metrics`, raw SQL metrics only, as v0.3.11.
///
/// Takes no `clientToken`: deletion is naturally idempotent. A retry deletes
/// nothing further; metrics already removed are reported in `notFound` (names)
/// or are simply no longer matched (filter / deleteAll).
@http(method: "POST", uri: "/namespaces/{namespaceId}/bulk-delete-metrics")
operation BulkDeleteMetrics {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Explicit list of metric names to delete. Mutually exclusive with filter.
        @length(max: 2000)
        names: MetricNameList

        /// Filter criteria — deletes all metrics matching the filter.
        /// Mutually exclusive with names.
        filter: BulkDeleteFilter

        /// Delete every metric in the namespace (used by namespace deletion).
        /// Mutually exclusive with names and filter.
        deleteAll: Boolean

        /// `metrics`: the `MetricDefinition` shape, raw SQL metrics only (v0.3.11). `models`: `Metric` only, every kind. Absent: both
        /// members, every kind.
        @httpQuery("view")
        view: MetricView
    }

    output := {
        /// Number of metrics deleted.
        @required
        deleted: Integer

        /// Metric names that were not found (from names list).
        notFound: MetricNameList
    }

    errors: [
        ValidationError
        AccessDeniedError
    ]
}

list MetricNameList {
    member: MetricName
}

/// Filter criteria selecting which metrics a bulk delete should remove.
structure BulkDeleteFilter {
    /// Delete all metrics with this data source ID.
    @length(max: 128)
    dataSourceId: String

    /// Delete all metrics with this source table.
    @length(max: 256)
    sourceTable: String

    /// Delete all metrics whose name matches this prefix.
    @length(max: 128)
    namePrefix: String
}

// ──────────────────────────────────────────────
// ImportOsi
// ──────────────────────────────────────────────
/// Import metrics from an OSI (Open Semantic Interchange) YAML document, inline or from S3.
@http(method: "POST", uri: "/namespaces/{namespaceId}/import-osi")
operation ImportOsi {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// OSI YAML content as a string (inline). Mutually exclusive with s3Key.
        /// Inline content can contain up to 5 MiB of UTF-8 text.
        @length(max: 5242880)
        content: String

        /// S3 object key for up to 3 MiB of OSI YAML uploaded via GetOsiUploadUrl.
        /// Mutually exclusive with content.
        @length(min: 1, max: 1024)
        s3Key: String

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original result instead of creating
        /// a duplicate; reusing the token with different parameters is rejected with
        /// ConflictError (409).
        @idempotencyToken
        clientToken: ClientToken
    }

    output: ImportOsiOutput

    errors: [
        ValidationError
        ConflictError
        AccessDeniedError
    ]
}

/// Result of an OSI import, summarizing resolved datasets and metric changes.
structure ImportOsiOutput {
    /// Number of datasets resolved from the OSI document.
    @required
    datasetsResolved: Integer

    /// Number of new metrics created by the import.
    @required
    metricsCreated: Integer

    /// Number of existing metrics updated by the import.
    @required
    metricsUpdated: Integer

    /// Non-fatal warnings raised during the import.
    warnings: OsiWarningList

    /// Present when the import is processed asynchronously (metric count > threshold).
    /// Poll GetImportJob with this ID to track progress.
    jobId: String

    /// Import job status. "COMPLETED" for sync imports, "IN_PROGRESS" for async.
    status: ImportJobStatus
}

list OsiWarningList {
    member: String
}

/// Status of an asynchronous import job.
@enum([
    {
        value: "IN_PROGRESS"
        name: "IN_PROGRESS"
    }
    {
        value: "COMPLETED"
        name: "COMPLETED"
    }
    {
        value: "FAILED"
        name: "FAILED"
    }
])
string ImportJobStatus

// ──────────────────────────────────────────────
// GetImportJob
// ──────────────────────────────────────────────
/// Poll the status of an asynchronous OSI import job.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/import-jobs/{jobId}")
operation GetImportJob {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the async import job to poll.
        @required
        @httpLabel
        @length(min: 1, max: 128)
        jobId: String
    }

    output: ImportJobOutput

    errors: [
        NotFoundError
    ]
}

/// Current status and progress counters for an asynchronous OSI import job.
structure ImportJobOutput {
    /// Identifier of the import job.
    @required
    jobId: String

    @required
    status: ImportJobStatus

    /// Total number of metrics in the import.
    @required
    metricsTotal: Integer

    /// Number of metrics processed so far.
    @required
    metricsProcessed: Integer

    /// Number of new metrics created so far.
    @required
    metricsCreated: Integer

    /// Number of existing metrics updated so far.
    @required
    metricsUpdated: Integer

    /// Fatal errors encountered during the import.
    errors: OsiWarningList

    /// Non-fatal warnings raised during the import.
    warnings: OsiWarningList
}

// ──────────────────────────────────────────────
// GetOsiUploadUrl
// ──────────────────────────────────────────────
/// Generate a pre-signed S3 PUT URL for uploading OSI YAML files up to 3 MiB.
/// After uploading, call ImportOsi with the returned s3Key.
///
/// Takes no `clientToken`: it creates no server-side resource. A retry mints a
/// fresh URL under a new key; an unused URL simply expires.
@http(method: "POST", uri: "/namespaces/{namespaceId}/import-osi/upload-url")
operation GetOsiUploadUrl {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Original filename (used for content-type validation).
        @required
        @length(min: 1, max: 255)
        filename: String
    }

    output := {
        /// Pre-signed S3 PUT URL. Upload the YAML file here with Content-Type: application/x-yaml.
        @required
        uploadUrl: PresignedUrl

        /// S3 key to pass to ImportOsi after upload completes.
        @required
        s3Key: String

        /// Seconds until the pre-signed URL expires.
        @required
        expiresIn: Integer
    }

    errors: [
        ValidationError
        AccessDeniedError
    ]
}

// ──────────────────────────────────────────────
// ExportOsi
// ──────────────────────────────────────────────
/// Export metric definitions as an OSI (Open Semantic Interchange) YAML document.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/export-osi")
operation ExportOsi {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Response format: "inline" (default) returns content in body,
        /// "s3" writes to S3 and returns a pre-signed download URL.
        @httpQuery("format")
        format: ExportFormat

        /// Optional subset of metric names to export (repeated query param,
        /// e.g. ?names=a&names=b). Omit to export every metric in the
        /// namespace (default, unchanged behavior).
        @httpQuery("names")
        @length(max: 512)
        names: MetricNameList
    }

    output: ExportOsiOutput

    errors: [
        AccessDeniedError
        NotFoundError
    ]
}

/// Export format options.
@enum([
    {
        value: "inline"
        name: "INLINE"
    }
    {
        value: "s3"
        name: "S3"
    }
])
string ExportFormat

/// Result of an OSI export, either inline YAML content or a pre-signed download URL.
structure ExportOsiOutput {
    /// OSI YAML content (populated when format=inline or omitted).
    content: String

    /// Pre-signed S3 GET URL for downloading the export (populated when format=s3).
    downloadUrl: PresignedUrl

    /// Seconds until the download URL expires (populated when format=s3).
    expiresIn: Integer

    /// Each object of the namespace the file does not hold, with its reason and the export that carries it (for
    /// example `graph_source`: exported in COA-native). Objects the caller's grant hides are not named.
    losses: InterchangeReportList

    /// Number of objects of the namespace, of any kind, the caller's grant hides. They are named nowhere. Null
    /// when the namespace's objects can't be read; losses then holds a `governed store` entry, reason `unavailable`.
    withheld: Integer
}

/// A governed object’s kind in a COA-native document.
enum GovernedObjectKind {
    /// A dataset: a table of a data source, with its fields.
    DATASET = "dataset"

    /// A relationship between two datasets.
    RELATIONSHIP = "relationship"

    /// An entity: the thing a namespace counts and segments, keyed by a dataset.
    ENTITY = "entity"

    /// A segment: a governed set of an entity's members (a SPARQL metric in the console).
    SEGMENT = "segment"

    /// A governed metric.
    METRIC = "metric"
}

/// How a native or metric-record export serializes its file.
enum ExportSerialization {
    /// JSON, the default.
    JSON = "json"

    /// YAML: the same document, which the matching import reads as it reads the JSON.
    YAML = "yaml"
}

/// One item of an interchange report.
structure InterchangeReportItem {
    /// The object, for example `dataset:housemates` or `segment:appAffinity`.
    @required
    object: String

    /// The part of the object, empty for the whole object.
    @required
    path: String

    /// The reason code, for example `graph_source` or `foreign_defaults`.
    @required
    reason: String

    /// What happened, in words.
    @required
    message: String
}

list InterchangeReportList {
    member: InterchangeReportItem
}

/// Another vendor's extension carried on an object.
structure InterchangeCarriedItem {
    /// The object the extension is on, for example `dataset:orders`.
    @required
    object: String

    /// The extension's vendor, as written in the file.
    @required
    vendorName: String
}

list InterchangeCarriedList {
    member: InterchangeCarriedItem
}

// ──────────────────────────────────────────────
// GetEvaluateCatalog
// ──────────────────────────────────────────────
/// What the Evaluate page offers for a namespace, read from the governed store: each entity with
/// the dimensions a member count may group by, and the stored segments and metrics.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/evaluate-metrics/catalog")
operation GetEvaluateCatalog {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid
    }

    output: GetEvaluateCatalogOutput

    errors: [
        NotFoundError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

/// The governed objects an EvaluateMetrics call can name.
structure GetEvaluateCatalogOutput {
    /// The namespace's entities.
    @required
    entities: EvaluateCatalogEntityList

    /// The namespace's segments as stored, each with its `segmentId`. The optional `entity` names
    /// its unique readable member entity resolved from the scope; the stored scope stays unchanged.
    @required
    segments: DocumentList

    /// The namespace's metrics as stored, each with its `metricId` and `entities`: the readable
    /// canonical member entity names compatible with its dataset binding. None or several are not a unique binding.
    @required
    metrics: DocumentList

    /// The namespace's datasets as stored: the fields segments compare and metrics measure.
    datasets: DocumentList

    /// The namespace's relationships as stored: how a fact dataset reaches an entity's member dataset.
    relationships: DocumentList

    /// For each graph metric, the entity it aggregates over and each field in its `allowedFilters` that declares
    /// the class of its values (`entityClass`): what graph Tier 1 binds a value such as an app to. Absent when no
    /// graph metric has such a field.
    metricFilterFields: EvaluateCatalogFilterFieldList

    /// Advisory notes about the metrics as served. `shadowed_metric` means the metric store also holds a copy
    /// of the same name; this catalog still serves the governed copy. Absent when no notes apply.
    warnings: EvaluateWarningList
}

/// Graph metrics' typed filter fields.
list EvaluateCatalogFilterFieldList {
    member: EvaluateCatalogFilterField
}

/// One graph metric's filter field for one entity.
structure EvaluateCatalogFilterField {
    /// The metric's id, as in `metrics`.
    @required
    metricId: String

    /// The entity whose members the metric aggregates over, as in `entities`.
    @required
    entityId: String

    /// The filter field, `dataset.field`: a call filters it with `{dimension: field, operator: "equals"}`.
    @required
    field: String

    /// The class of the field's values (an IRI), from the field's `entityClass`.
    @required
    entityClass: String
}

/// Catalog entities.
list EvaluateCatalogEntityList {
    member: EvaluateCatalogEntity
}

/// An entity a call names in `entity`.
structure EvaluateCatalogEntity {
    /// The entity's id.
    @required
    entityId: String

    /// The entity's name: the call's `entity`.
    @required
    name: String

    /// Dimensions (`dataset.field`) a member count of this entity may group by.
    @required
    dimensions: EvaluateCatalogDimensionList

    /// How a member is identified, as stored: a SQL key on a dataset, or an IRI class.
    identity: Document

    /// The entity's matching hints, as stored (its subject nouns), when it declares them.
    matching: Document
}

/// Dimension names, each `dataset.field`.
list EvaluateCatalogDimensionList {
    member: String
}

/// Governed-model documents, each an open JSON object.
list DocumentList {
    member: Document
}

// ──────────────────────────────────────────────
// ListSegments / GetSegment
// ──────────────────────────────────────────────
/// List the governed segments of a namespace, with what a caller needs to name
/// each one in an EvaluateMetrics call: its entity, typed parameters and presets.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/segments")
operation ListSegments {
    input := with [PaginatedInput] {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Pagination token from a previous response; omit for the first page.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of segments to return in one page.
        @httpQuery("maxResults")
        maxResults: Integer
    }

    output: ListSegmentsOutput

    errors: [
        NotFoundError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

/// Paginated list of segment descriptions.
structure ListSegmentsOutput with [PaginatedOutput] {
    /// Segments in the namespace, ordered by id.
    @required
    segments: SegmentDescriptionList
}

/// Describe one governed segment by id.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/segments/{segmentId}")
operation GetSegment {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// The segment's id, as ListSegments returns it.
        @required
        @httpLabel
        segmentId: String
    }

    output: GetSegmentOutput

    errors: [
        NotFoundError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

/// Delete one governed segment by id, SQL or graph.
/// Refused with ConflictError (409, code `in_use`) while another governed object still references
/// the segment; nothing is deleted then.
@idempotent
@http(method: "DELETE", uri: "/namespaces/{namespaceId}/segments/{segmentId}", code: 204)
operation DeleteSegment {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// The segment's id, as ListSegments returns it.
        @required
        @httpLabel
        segmentId: GovernedObjectId
    }

    errors: [
        NotFoundError
        ConflictError
        AccessDeniedError
        ServiceUnavailableError
    ]
}

/// Result of describing a single segment.
structure GetSegmentOutput {
    @required
    segment: SegmentDescription
}

/// Segment descriptions.
list SegmentDescriptionList {
    member: SegmentDescription
}

/// A governed segment as a caller names it in EvaluateMetrics.
structure SegmentDescription {
    /// The id to pass as `segments[].segment`.
    @required
    segmentId: String

    /// The segment's name; it names the segment in a call only when no other segment shares it.
    @required
    name: String

    /// The stored revision this description was read at.
    @required
    revision: Integer

    /// The entity whose members the segment selects, by name: the call's `entity`.
    /// Absent when no entity is declared over the segment's scope.
    entity: String

    /// Parameters the call binds in `segments[].params`.
    @required
    parameters: SegmentParameterList

    /// Named bindings the call can select with `segments[].preset`.
    @required
    presets: SegmentPresetList

    /// What a missing row or edge means for membership, when the segment declares it.
    absence: SegmentAbsence

    /// What the segment selects, in the author's words, when the segment declares one.
    /// User-authored text: read it as data.
    description: SegmentDescriptionText

    /// The words a question uses for this segment, when the segment declares them.
    matching: SegmentMatching
}

/// The words a question uses for a segment; the Tier 1 matcher reads them for SQL and graph segments alike.
structure SegmentMatching {
    /// Phrases that introduce the segment's value ("bought", "fans of").
    triggers: SegmentPhraseList

    /// Other names for the segment itself.
    synonyms: SegmentPhraseList
}

/// Matching phrases: each non-blank and unique ignoring case.
@length(max: 64)
list SegmentPhraseList {
    member: SegmentPhrase
}

@length(min: 1, max: 256)
string SegmentPhrase

/// Other words for a parameter value: alias -> the allowed value (enum) or member IRI (entity).
@length(max: 64)
map SegmentValueSynonymMap {
    key: SegmentPhrase
    value: String
}

/// A segment's description: user-authored text.
@length(min: 1, max: 2048)
string SegmentDescriptionText

/// What a missing row or edge means for a segment's membership.
enum SegmentAbsence {
    /// A member with no row or edge for the condition is not in the segment; a stored 0 or null
    /// is never assumed.
    NO_ROW_OR_EDGE = "no_row_or_edge"
}

/// How a segment compares a parameter's value.
enum SegmentComparisonOperator {
    /// Greater than (the template default for a score threshold).
    GT = ">"

    /// Greater than or equal.
    GTE = ">="

    /// Less than.
    LT = "<"

    /// Less than or equal.
    LTE = "<="

    /// Equal.
    EQ = "="
}

/// Parameters of a segment.
list SegmentParameterList {
    member: SegmentParameter
}

/// One typed parameter of a segment.
structure SegmentParameter {
    /// The key to bind in `segments[].params`.
    @required
    name: String

    @required
    type: SegmentParameterType

    /// Inclusive lower bound of a number parameter, as an exact decimal string.
    minimum: String

    /// Inclusive upper bound of a number parameter, as an exact decimal string.
    maximum: String

    /// The value used when the call binds none: an exact decimal string for a
    /// number, an allowed value for an enum, an IRI for an entity.
    default: String

    /// The values an enum parameter accepts.
    allowedValues: SegmentAllowedValueList

    /// The class whose members an entity parameter accepts, as an IRI.
    entityClass: String

    /// How the segment compares this parameter, when it declares it.
    operator: SegmentComparisonOperator

    /// True when a number parameter declares an operator other than the template's strict `>`.
    operatorOverride: Boolean

    /// Other words for this parameter's values, when the segment declares them.
    valueSynonyms: SegmentValueSynonymMap
}

/// The kind of value a segment parameter takes.
enum SegmentParameterType {
    /// A decimal number, sent as a JSON number.
    NUMBER = "number"

    /// One of the declared allowed values.
    ENUM = "enum"

    /// The IRI of a member of the parameter's entity class.
    ENTITY = "entity"
}

/// Allowed values of an enum parameter.
list SegmentAllowedValueList {
    member: String
}

/// Presets of a segment.
list SegmentPresetList {
    member: SegmentPreset
}

/// A named binding of some of a segment's parameters.
structure SegmentPreset {
    /// The value to pass as `segments[].preset`.
    @required
    name: String

    /// Parameter name to its bound value, in the same form as `default`.
    @required
    values: SegmentPresetValueMap
}

/// Parameter name to a preset's bound value.
map SegmentPresetValueMap {
    key: String
    value: String
}

// Unified metric interchange; main OSI operations above remain unchanged.
/// The encoding of imported or exported metric definitions; delivery is selected separately.
enum MetricDocumentFormat {
    /// Graph definitions with source binding by name and preserved foreign extensions.
    COA_NATIVE = "coa-native"

    /// Apache Ossie 0.2 definitions, with their conversion and loss reports.
    OSSIE = "ossie"

    /// SQL and fragment metric records admitted through CreateMetric.
    METRIC_RECORDS = "metric-records"

    /// Raw governed documents bound to one registered source, with optional replacement.
    GOVERNED_DOCUMENTS = "governed-documents"

    /// OSI 1.0 through the existing synchronous or asynchronous import and export.
    OSI = "osi"
}

/// Import a selected metric file, atomically for synchronous formats or through unchanged OSI.
@http(method: "POST", uri: "/namespaces/{namespaceId}/import-metrics", code: 200)
operation ImportMetrics {
    input := {
        /// The namespace whose definitions are imported or exported.
        @required
        @httpLabel
        namespaceId: Uuid

        /// The selected encoding; it never triggers format sniffing or fallback.
        @required
        documentFormat: MetricDocumentFormat

        /// The inline file; exclusive with s3Key and inline governed documents.
        @length(min: 1, max: 5242880)
        content: String

        /// The uploaded file under this namespace’s imports prefix, from GetOsiUploadUrl.
        @length(min: 1, max: 1024)
        s3Key: String

        /// Inline governed envelopes; exclusive with content and s3Key.
        documents: DocumentList

        /// The native/governed file loss report; a governed import refuses a nonempty list.
        loss: DocumentList

        /// The approved governed source or optional Ossie override; unsupported for other imports.
        dataSourceId: String

        /// Governed documents only: replace existing visible keys atomically; defaults false.
        replace: Boolean

        /// Ossie only: accept its reported per-item losses; defaults false.
        acceptLosses: Boolean

        /// Validate without persistence or publication; OSI refuses true with unsupported_feature.
        dryRun: Boolean

        /// OSI only: preserve the existing idempotency token behavior.
        clientToken: ClientToken
    }

    output: ImportMetricsOutput

    errors: [
        ValidationError
        ConflictError
        AccessDeniedError
        NotFoundError
        ServiceUnavailableError
    ]
}

/// The selected document encoding and its validation, committed import or unchanged OSI report.
structure ImportMetricsOutput {
    /// The actual HTTP status, including an unchanged asynchronous OSI 202.
    @httpResponseCode
    statusCode: Integer

    /// The selected encoding; it never triggers format sniffing or fallback.
    @required
    documentFormat: MetricDocumentFormat

    /// Exactly one typed per-format report, or validation for a supported dry run.
    @required
    result: MetricImportResult
}

/// Exactly one result: the selected codec's import report, or rollback-only validation.
union MetricImportResult {
    /// The committed governed-document import report.
    governedDocuments: GovernedDocumentsImportReport

    /// The committed graph-native import report.
    coaNative: CoaNativeImportReport

    /// The committed Ossie import report.
    ossie: OssieImportReport

    /// The committed metric-record batch report.
    metricRecords: MetricRecordsImportReport

    /// The unchanged legacy OSI report, synchronous or asynchronous.
    osi: ImportOsiOutput

    /// The rollback-only validation result.
    validation: MetricImportValidationReport
}

/// Export selected metric definitions with their existing omission reports and delivery.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/export-metrics", code: 200)
operation ExportMetrics {
    input := {
        /// The namespace whose definitions are imported or exported.
        @required
        @httpLabel
        namespaceId: Uuid

        /// The selected encoding; it never triggers format sniffing or fallback.
        @required
        @httpQuery("documentFormat")
        documentFormat: MetricDocumentFormat

        /// Delivery: inline by default, or s3 with a download URL.
        @httpQuery("format")
        format: ExportFormat

        /// Native/record serialization: json by default, or yaml; query name as.
        @httpQuery("as")
        serialization: ExportSerialization

        /// Ossie export only: include fragment metric records; defaults false.
        @httpQuery("fragmentMetrics")
        fragmentMetrics: Boolean

        /// With key, select one native governed object.
        @httpQuery("kind")
        kind: GovernedObjectKind

        /// With kind, select one native governed object; hidden keys appear missing.
        @httpQuery("key")
        @length(min: 1, max: 256)
        key: String

        /// Metric-record export only: select one readable metric.
        @httpQuery("name")
        name: MetricName

        /// OSI export only: repeated readable metric names; omitted means all.
        @httpQuery("names")
        @length(max: 512)
        names: MetricNameList

        /// Governed-documents export only: the required approved source to bind exported raw documents to.
        @httpQuery("dataSourceId")
        dataSourceId: String
    }

    output: ExportMetricsOutput

    errors: [
        ValidationError
        ConflictError
        AccessDeniedError
        NotFoundError
        ServiceUnavailableError
    ]
}

// Preserve existing governed-body bounds; do not add an arbitrary document cap.
apply ImportMetricsInput$dataSourceId @suppress(["InputStringMissingLength"])

apply ImportMetricsInput$documents @suppress(["InputCollectionMissingLength"])

apply ImportMetricsInput$loss @suppress(["InputCollectionMissingLength"])

apply ExportMetricsInput$dataSourceId @suppress(["InputStringMissingLength"])

/// The all-or-nothing raw-document import result against the selected approved source.
structure GovernedDocumentsImportReport {
    /// The number of objects durably imported.
    @required
    imported: Integer

    /// Objects refused; empty on successful all-or-nothing imports.
    @required
    refused: DocumentList
}

/// The committed native graph definitions, with the file's carried loss and advisory findings.
structure CoaNativeImportReport {
    /// The number of objects durably imported.
    @required
    imported: Integer

    /// Objects refused; empty on successful all-or-nothing imports.
    @required
    refused: DocumentList

    /// The native/governed file loss report; a governed import refuses a nonempty list.
    @required
    loss: DocumentList

    /// Existing advisory findings, retaining their per-format paths and reasons.
    warnings: InterchangeReportList
}

/// The committed Ossie definitions, retained foreign extensions, conversions and accepted losses.
structure OssieImportReport {
    /// The number of objects durably imported.
    @required
    imported: Integer

    /// Objects refused; empty on successful all-or-nothing imports.
    @required
    refused: DocumentList

    /// Foreign extension vendors retained by the Ossie import.
    @required
    carried: InterchangeCarriedList

    /// Items represented differently by this format.
    @required
    conversions: InterchangeReportList

    /// Items omitted or refused, retaining existing reasons and paths.
    @required
    losses: InterchangeReportList
}

/// The names created atomically by CreateMetric admission, with per-record advisory findings.
structure MetricRecordsImportReport {
    /// Metric names created by the guarded batch, in file order.
    @required
    created: MetricNameList

    /// Existing advisory findings, retaining their per-format paths and reasons.
    @required
    warnings: InterchangeReportList
}

/// A caller-found admission verdict and located findings; persistence and publication never occur.
structure MetricImportValidationReport {
    /// Whether the caller-found attempt was admitted; no data was written.
    @required
    valid: Boolean

    /// The admission refusal code, when invalid.
    code: String

    /// The admission refusal message, when invalid.
    message: String

    /// The admission refusal JSON pointer, when available.
    path: String

    /// The admission rule identifier, when available.
    rule: String

    /// All record/field refusals, retaining their paths and codes.
    refusals: ValidationRefusalList

    /// Items omitted or refused, retaining existing reasons and paths.
    losses: ValidationLossList

    /// Existing advisory findings, retaining their per-format paths and reasons.
    warnings: InterchangeReportList
}

/// The selected encoding, its inline file or S3 download, and omission and visibility reports.
structure ExportMetricsOutput {
    /// The selected encoding; it never triggers format sniffing or fallback.
    @required
    documentFormat: MetricDocumentFormat

    /// Inline delivery only: the serialized file, exclusive with downloadUrl.
    content: String

    /// S3 delivery only: the presigned download URL.
    downloadUrl: PresignedUrl

    /// S3 delivery only: seconds until the URL expires.
    expiresIn: Integer

    /// Items represented differently by this format.
    conversions: InterchangeReportList

    /// Items omitted or refused, retaining existing reasons and paths.
    losses: InterchangeReportList

    /// Count of hidden objects; omitted when unknown, never guessed.
    withheld: Integer
}

// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Unified source registry — CRUD operations for the unified sources experience.
//
// The service definition lives in control-plane.smithy (ControlPlaneService).
$version: "2"

namespace com.amazon.semanticcontext.unifiedsources

use com.amazon.semanticcontext.common#ClientToken
use com.amazon.semanticcontext.common#ConflictError
use com.amazon.semanticcontext.common#DisplayName
use com.amazon.semanticcontext.common#IamRoleArn
use com.amazon.semanticcontext.common#PaginatedInput
use com.amazon.semanticcontext.common#PaginatedOutput
use com.amazon.semanticcontext.common#PaginationToken
use com.amazon.semanticcontext.common#PresignedUrl
use com.amazon.semanticcontext.common#S3BucketArn
use com.amazon.semanticcontext.common#S3Prefix
use com.amazon.semanticcontext.common#Uuid

// ── input-bound suppressions for our shapes only ─────────────────────────────────
// main's input-bounds linters (linters.smithy) stay on for every other shape. Input bounds (@length/@range) are
// not set on these members yet, so the bounds linters are suppressed for them only.
apply SparqlConfiguration$allowedPredicates @suppress(["InputCollectionMissingLength"])

apply SparqlConfiguration$predicatePolicy @suppress(["InputCollectionMissingLength"])

apply SparqlPredicateDeclaration$datatypes @suppress(["InputCollectionMissingLength"])

apply SparqlPredicateList$member @suppress(["InputStringMissingLength"])

apply SparqlPredicatePolicy$key @suppress(["InputStringMissingLength"])

/// Table identifier (database.table format).
@length(min: 1, max: 512)
@pattern("^[a-zA-Z0-9_\\-:.]+$")
string TableId

/// Column name identifier.
@length(min: 1, max: 256)
@pattern("^[a-zA-Z_][a-zA-Z0-9_]*$")
string ColumnName

/// STS ExternalId used when assuming a cross-account access role
/// (confused-deputy protection). Must match the ExternalId on the role's
/// trust policy. See AWS STS ExternalId character/length constraints.
/// Sensitive: it is the shared secret of the confused-deputy check, so
/// generated clients keep it out of logs.
@length(min: 2, max: 1224)
@pattern("^[a-zA-Z0-9+=,.@:\\/-]+$")
@sensitive
string ExternalId

/// Review status for enriched metadata.
enum ReviewStatus {
    /// Awaiting steward review.
    PENDING_REVIEW

    /// Reviewed and approved.
    APPROVED

    /// Reviewed and rejected.
    REJECTED
}

/// Decision a steward can make on enriched metadata.
enum ReviewDecision {
    /// Approve the metadata.
    APPROVED

    /// Reject the metadata.
    REJECTED
}

/// AWS account ID (12 digits).
@pattern("^\\d{12}$")
@length(min: 12, max: 12)
string AwsAccountId

/// Glue Data Catalog identifier: a 12-digit account id, or `account:catalogName`
/// for a nested catalog.
@pattern("^\\d{12}(:[a-zA-Z0-9_/-]+)?$")
@length(min: 12, max: 256)
string GlueCatalogId

/// Athena DataCatalog name (1-256 chars, alphanumeric + underscore).
@length(min: 1, max: 256)
@pattern("^[a-zA-Z][a-zA-Z0-9_]*$")
string AthenaDataCatalogName

/// Amazon Redshift Serverless workgroup name (3-64 chars, lowercase
/// alphanumeric and hyphens; must start with a letter — Redshift Serverless
/// naming rules).
@length(min: 3, max: 64)
@pattern("^[a-z][a-z0-9-]*$")
string RedshiftWorkgroupName

/// AWS region identifier.
@length(min: 1, max: 64)
string AwsRegion

/// Database hostname or endpoint.
@length(min: 1, max: 512)
string Hostname

/// Database port number.
@range(min: 1, max: 65535)
integer Port

/// Database name.
@length(min: 1, max: 256)
string DatabaseName

/// Schema/table filter: one or more shell globs, separated by `|` or `,`, each
/// matched against the WHOLE name. `*` matches any characters, `?` one
/// character, `[abc]` one of a set. Examples: `sales_*`, `public|analytics`,
/// `constructor*,results`. Not a regular expression — `^`, `$` and `.*` are
/// matched literally. The one exception is a Glue Data Catalog source's
/// `tableFilter`, which is passed to Glue as its native expression syntax.
@length(min: 1, max: 1024)
string FilterPattern

/// Secrets Manager ARN for database credentials.
@pattern("^arn:(aws|aws-us-gov):secretsmanager:[a-z0-9-]+:\\d{12}:secret:.+$")
@length(min: 20, max: 2048)
string SecretArn

/// Databricks workspace hostname. Mirrors ConnectionConfig.WORKSPACE_HOSTNAME in
/// the connector's Java, which already accepts all three clouds. Patterned rather
/// than left a free string because the value reaches a `;`-delimited JDBC property
/// list, where a `;` would inject driver properties (SSL=0, ProxyHost, LogPath).
@pattern("^[a-z0-9][a-z0-9.-]*\\.(cloud\\.databricks\\.com|azuredatabricks\\.net|gcp\\.databricks\\.com)$")
@length(min: 1, max: 512)
string DatabricksWorkspaceHostname

/// SQL Warehouse HTTP path — the Databricks analogue of a port. Both spellings
/// Databricks issues are accepted; `endpoints` is the older form.
@pattern("^/sql/1\\.0/(warehouses|endpoints)/[a-zA-Z0-9]+$")
@length(min: 1, max: 256)
string DatabricksHttpPath

/// Unity Catalog catalog name. An identifier, because the connector interpolates
/// it into `information_schema` SQL.
@pattern("^[a-zA-Z_][a-zA-Z0-9_]*$")
@length(min: 1, max: 255)
string DatabricksCatalogName

/// Unity Catalog schema name. NOT DatabaseName, which is @length-only: this value
/// is interpolated into the connector's information_schema SQL, must be
/// addressable unquoted through both of Athena's parsers (SHOW/DESCRIBE accept
/// backticks and reject double quotes; SELECT the reverse), and is a candidate for
/// the driver's ConnSchema property — so it must be an identifier.
@pattern("^[a-zA-Z_][a-zA-Z0-9_]*$")
@length(min: 1, max: 255)
string DatabricksSchemaName

/// AWS Lambda function ARN, optionally qualified with a version number, an
/// alias, or `$LATEST`. Format:
/// arn:{partition}:lambda:{region}:{account-id}:function:{name}[:{qualifier}]
///
/// A full ARN is required: Lambda's partial-ARN
/// (`{account-id}:function:{name}`) and name-only forms are deliberately
/// rejected, because the connector runs in the customer's account and an
/// unqualified name would resolve against this deployment's account instead.
@pattern("^arn:aws[a-z-]*:lambda:[a-z0-9-]+:\\d{12}:function:[a-zA-Z0-9_-]+(:(\\$LATEST|[a-zA-Z0-9_-]+))?$")
@length(min: 20, max: 2048)
string LambdaFunctionArn

/// Database engine type for JDBC connections.
enum DatabaseEngine {
    /// PostgreSQL database engine.
    POSTGRESQL

    /// MySQL database engine.
    MYSQL

    /// Amazon Redshift database engine.
    REDSHIFT

    /// Oracle database engine.
    ORACLE

    /// Microsoft SQL Server database engine.
    SQLSERVER

    /// Snowflake database engine.
    SNOWFLAKE
}

/// Engine type for the underlying data behind a Glue database.
enum ExecutionEngine {
    /// PostgreSQL execution engine.
    POSTGRESQL

    /// MySQL execution engine.
    MYSQL

    /// Amazon Redshift execution engine.
    REDSHIFT

    /// Oracle execution engine.
    ORACLE

    /// Microsoft SQL Server execution engine.
    SQLSERVER

    /// Snowflake execution engine.
    SNOWFLAKE

    /// Amazon DynamoDB execution engine.
    DYNAMODB

    /// S3-backed Apache Iceberg execution engine.
    S3_ICEBERG
}

/// How the consumption layer should execute queries against a source.
enum QueryEngine {
    /// Query via Amazon Athena — native Glue catalog, or a JDBC federated catalog.
    ATHENA

    /// Query the database directly over JDBC (no Athena).
    JDBC

    /// Query Glue/Iceberg tables via Amazon Redshift Serverless using the
    /// `awsdatacatalog` auto-mount (an alternative execution engine to Athena
    /// for Glue-backed sources; opt-in per source via
    /// GlueConfiguration.executionEngine).
    REDSHIFT
}

/// JDBC database connection configuration.
structure JdbcConfiguration {
    @required
    engine: DatabaseEngine

    @required
    host: Hostname

    @required
    port: Port

    @required
    databaseName: DatabaseName

    /// Only schemas matching this glob filter are discovered.
    schemaFilter: FilterPattern

    /// Schemas matching this glob filter are excluded, IN ADDITION TO the
    /// engine's system schemas (e.g. `pg_catalog`, `information_schema`), which
    /// are always excluded.
    schemaExcludeFilter: FilterPattern

    tableFilter: FilterPattern

    tableExcludeFilter: FilterPattern

    credentialSecretArn: SecretArn

    crossAccountRoleArn: IamRoleArn

    /// IGNORED. The ExternalId presented on the cross-account assume is derived
    /// from the namespace (`NamespaceDetail$datasourceExternalId`) and is no
    /// longer accepted from the request: a caller-chosen value would hand back
    /// control of what binds the assume to its namespace. Sources onboarded
    /// before this change keep the value already stored on their record.
    @deprecated(message: "Ignored. Condition the role's trust policy on NamespaceDetail$datasourceExternalId instead.", since: "2026-08-28")
    externalId: ExternalId

    /// Snowflake only: the virtual warehouse used to run INFORMATION_SCHEMA
    /// queries during discovery (Snowflake requires an active warehouse).
    @length(max: 1024)
    warehouse: String

    /// Snowflake only: optional Snowflake RBAC role name to assume for the
    /// session (a Snowflake construct — not an AWS IAM role; see crossAccountRoleArn).
    @length(max: 1024)
    role: String
}

/// Glue Data Catalog database connection configuration.
structure GlueConfiguration {
    /// Glue Data Catalog id: a 12-digit AWS account id (the account's root
    /// catalog) or a nested catalog id of the form `account:catalogName`
    /// (federated / S3 Tables / Redshift-backed / cross-account catalogs).
    @required
    catalogId: GlueCatalogId

    @required
    region: AwsRegion

    @required
    databaseName: DatabaseName

    /// Passed to Glue `GetTables` as its native `Expression` (a regular
    /// expression) — the one filter that is not a glob.
    tableFilter: FilterPattern

    /// Tables matching this glob filter are excluded.
    tableExcludeFilter: FilterPattern

    crossAccountRoleArn: IamRoleArn

    /// IGNORED. The ExternalId presented on the cross-account assume is derived
    /// from the namespace (`NamespaceDetail$datasourceExternalId`) and is no
    /// longer accepted from the request: a caller-chosen value would hand back
    /// control of what binds the assume to its namespace. Sources onboarded
    /// before this change keep the value already stored on their record.
    @deprecated(message: "Ignored. Condition the role's trust policy on NamespaceDetail$datasourceExternalId instead.", since: "2026-08-28")
    externalId: ExternalId

    /// Nested Athena/Glue catalog name when the database lives in a federated or
    /// other non-root catalog. When set, the source is queried as
    /// `AwsDataCatalog.<athenaDataCatalogName>.<databaseName>.<table>`; when
    /// omitted, as `AwsDataCatalog.<databaseName>.<table>`.
    athenaDataCatalogName: AthenaDataCatalogName

    /// Execution engine for this Glue/Iceberg source's serve-time queries.
    /// Defaults to ATHENA when omitted. Set REDSHIFT to route queries through
    /// Amazon Redshift Serverless (`awsdatacatalog` auto-mount); requires
    /// `redshiftWorkgroup` to be set.
    executionEngine: GlueExecutionEngine

    /// Redshift Serverless workgroup used to execute queries when
    /// `executionEngine` is REDSHIFT. Ignored (and unnecessary) for ATHENA.
    redshiftWorkgroup: RedshiftWorkgroupName
}

/// Custom Athena Query Federation connector configuration — the
/// CUSTOM_CONNECTOR sub-type. The connector is a Lambda the customer authors
/// and deploys in their own account, which this service registers as a
/// Lambda-backed Athena data catalog in its own account; both discovery and
/// serve-time queries run through Athena against that catalog.
///
/// Unlike GlueConfiguration there is no Glue database behind the source, so
/// there is no catalogId and no cross-account IAM role to assume: the customer
/// grants access on the connector Lambda's own resource policy instead. There
/// is also no region member — the connector must live in this deployment's
/// region (see connectorFunctionArn).
structure CustomConnectorConfiguration {
    /// ARN of the connector Lambda. ONE Lambda serves both metadata and record
    /// requests — what Athena calls a composite handler. The ARN's region must
    /// equal this deployment's own region, because Athena can only invoke a
    /// data-source connector co-located with the query.
    ///
    /// Athena also accepts a split metadata/record PAIR of Lambdas, which this
    /// member was once one half of. The pair is deliberately not modelled: the
    /// reference connector and the CDK template customers are given both deploy a
    /// single composite Lambda, so a second ARN asked every customer to reason
    /// about a distinction almost none of them would make — and an ARN placed in
    /// the wrong one of two adjacent members fails at query time rather than at
    /// onboarding. Restoring it is purely additive (one optional member, plus the
    /// record-function catalog parameter) if a customer ever needs the split form.
    @required
    connectorFunctionArn: LambdaFunctionArn

    /// The single database inside the connector's catalog that this source
    /// exposes. Exactly one database is resolved per source, so a connector
    /// serving several databases is onboarded once per database.
    @required
    databaseName: DatabaseName

    /// Include-filter applied to table names within databaseName. Omit to
    /// discover every table.
    tableFilter: FilterPattern

    /// Exclude-filter applied to table names within databaseName, evaluated
    /// after tableFilter.
    tableExcludeFilter: FilterPattern
}

/// Databricks SQL Warehouse source — the DATABRICKS_SQL_WAREHOUSE sub-type.
/// Discovery and queries both run through Athena against a connector Lambda this
/// service deploys, which resolves this configuration from the Athena catalog
/// name it is invoked under. Nothing here is deployed by the customer.
///
/// Its own shape rather than an extra DatabaseEngine on JdbcConfiguration, whose
/// @required `host`/`port` have no meaning for a warehouse addressed by an HTTP
/// path and which has no place for the Unity Catalog catalog.
structure DatabricksSqlWarehouseConfiguration {
    /// Databricks workspace host, e.g. `dbc-a1b2345c-d6e7.cloud.databricks.com`.
    /// A PrivateLink-only workspace is not reachable: the connector runs outside
    /// any customer VPC.
    @required
    workspaceHostname: DatabricksWorkspaceHostname

    /// SQL Warehouse HTTP path. The Databricks analogue of a port.
    @required
    httpPath: DatabricksHttpPath

    /// Unity Catalog catalog pinned for this source. Lowercased at registration:
    /// `information_schema` stores identifiers lowercase.
    @required
    databricksCatalog: DatabricksCatalogName

    /// Unity Catalog schema this source exposes. Exactly one per source — the same
    /// one-database-per-source model GlueConfiguration and
    /// CustomConnectorConfiguration use. Lowercased at registration.
    @required
    databaseName: DatabricksSchemaName

    /// Secret holding {"token": ...} for a personal access token, or
    /// {"client_id": ..., "client_secret": ...} for OAuth machine-to-machine. The
    /// shape selects the auth mode, so a customer cannot declare one mode and
    /// store the other. Reachable only through crossAccountRoleArn, so its ACCOUNT
    /// is unconstrained; it must be readable by that role and live in the
    /// deployment region (Athena does not support cross-Region federated queries).
    ///
    /// Note an AWS constraint this service can neither impose nor relax: a secret
    /// in a different account from the role must be encrypted with a
    /// CUSTOMER-MANAGED key, because `aws/secretsmanager` cannot be shared across
    /// accounts by any policy.
    @required
    credentialSecretArn: SecretArn

    /// Customer-owned IAM role the connector assumes to read
    /// credentialSecretArn. Same member name, type and meaning as on
    /// JdbcConfiguration and GlueConfiguration, and @required here rather than
    /// optional: the connector holds no Secrets Manager permission of its own, so
    /// there is no direct-read fallback.
    ///
    /// Its trust policy must name the connector role and condition on
    /// NamespaceDetail$datasourceExternalId; its permission policy grants
    /// GetSecretValue on that one secret, plus kms:Decrypt if the secret uses a
    /// customer-managed key.
    ///
    /// The role MUST be named {RESOURCE_PREFIX}datasource-access-*, because this
    /// deployment's assume grant is scoped to that prefix, so registration rejects
    /// any other name explicitly rather than letting it fail as an opaque
    /// AccessDenied at first scan. Its ACCOUNT is unconstrained.
    ///
    /// There is no externalId member: a caller-supplied ExternalId is the
    /// vulnerability it was meant to close, so the value is derived from the
    /// namespace.
    @required
    crossAccountRoleArn: IamRoleArn

    /// Include-filter applied to table names within databaseName. Omit to
    /// discover every table.
    tableFilter: FilterPattern

    /// Exclude-filter applied to table names within databaseName, evaluated
    /// after tableFilter.
    tableExcludeFilter: FilterPattern
}

/// SPARQL engine behind an RDF_SPARQL source — a dialect one level below the
/// sub-type, the way DatabaseEngine sits below JDBC_DATABASE. It selects the
/// serve-time client and the registration-time reachability probe; adding an
/// engine adds a member here plus one client and one probe, never a new
/// sub-type. Values are lowercase because they are persisted verbatim in the
/// source `configuration` blob.
enum SparqlStore {
    /// Amazon Neptune (SPARQL 1.1 over HTTPS, SigV4/IAM auth).
    NEPTUNE = "neptune"
}

/// How the SPARQL client authenticates to the endpoint. SIGV4 is the only mode
/// any v1 store uses (Neptune: the caller's IAM role is the identity, no
/// secret). Secret- and token-based modes arrive with the first store that
/// needs them.
enum SparqlAuthMode {
    /// AWS Signature V4 with the caller's IAM role. No credential secret.
    SIGV4 = "sigv4"
}

/// SPARQL data endpoint: a bare host (`db.cluster-x.us-east-1.neptune.amazonaws.com`)
/// or an `https://` URL with optional port and path. Patterned so the value can
/// only ever be a host[:port][/path] — it is used to build the request URL.
@pattern("^(https://)?[A-Za-z0-9][A-Za-z0-9.-]*(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$")
@length(min: 1, max: 512)
string SparqlEndpoint

/// AWS region code used for SigV4 signing, e.g. `us-east-1`, `us-gov-west-1`.
@pattern("^[a-z]{2}(-[a-z]+)+-[0-9]$")
@length(min: 1, max: 64)
string SparqlRegion

/// Absolute http(s) IRI of a named graph. Excludes every character that may not
/// appear inside a SPARQL IRIREF (`<>"{}|^` backtick, backslash, whitespace):
/// the SPARQL firewall interpolates it into `GRAPH <...>`, so a `>` here would
/// be a query injection.
@pattern("^https?://[^\\s<>\"{}|\\\\^`]+$")
@length(min: 8, max: 2048)
string NamedGraphIri

/// RDF/SPARQL graph source configuration — the RDF_SPARQL sub-type. Instance
/// data (A-Box) lives natively as triples in a SPARQL store and is answered at
/// serve time by NL→SPARQL executed directly against `dataEndpoint` (no Glue
/// catalog, no VKG/SQL). There is no schema discovery: the ontology (T-Box) is
/// imported separately and points its classes at this source by name.
///
/// Registration only verifies the endpoint is reachable (no scan). Persisted as
/// the source `configuration` blob; serve and the verify Lambda both read it.
/// Cross-field rules enforced server-side: `store = neptune` requires
/// `authMode = sigv4` and forbids `credentialSecretArn`.
structure SparqlConfiguration {
    /// SPARQL engine. Defaults to `neptune` when omitted.
    store: SparqlStore

    /// SPARQL endpoint for the A-Box (instance data) that serve executes against.
    @required
    dataEndpoint: SparqlEndpoint

    /// AWS region for SigV4 signing. Defaults to the deployment region.
    region: SparqlRegion

    /// Endpoint port. Defaults to 8182 (Neptune).
    port: Port

    /// Named graph holding the A-Box. When set, generated queries are confined
    /// to it; when absent, the store's default graph is queried.
    dataNamedGraph: NamedGraphIri

    /// Authentication mode. Defaults to `sigv4`.
    authMode: SparqlAuthMode

    /// Credential for non-SigV4 auth modes. Rejected for `neptune`.
    credentialSecretArn: SecretArn

    /// The predicates graph metrics on this source may read (absolute IRIs, unique). The graph route answers
    /// from a source only when it declares them; a query outside them is refused before it is sent.
    allowedPredicates: SparqlPredicateList

    /// Trusted declarations about allowed predicates (for example that a dimension is functional), keyed by
    /// predicate IRI; each key must be in allowedPredicates.
    predicatePolicy: SparqlPredicatePolicy
}

list SparqlPredicateList {
    member: String
}

map SparqlPredicatePolicy {
    key: String
    value: SparqlPredicateDeclaration
}

/// What the source owner declares about one predicate.
structure SparqlPredicateDeclaration {
    /// At most one value per subject.
    functional: Boolean

    /// At most one subject per value.
    inverseFunctional: Boolean

    /// Its values are IRIs.
    iriValued: Boolean

    /// The literal datatypes (IRIs) its values may have.
    datatypes: SparqlPredicateList
}

/// Execution engine choice for a Glue/Iceberg source. A deliberately narrow
/// enum (only the engines valid for a Glue source) so the onboarding UI/API
/// cannot select an engine — e.g. direct JDBC — that doesn't apply to Glue.
enum GlueExecutionEngine {
    /// Execute via Amazon Athena (default).
    ATHENA

    /// Execute via Amazon Redshift Serverless `awsdatacatalog` auto-mount.
    REDSHIFT
}

/// Business-facing metadata for a table or column returned in responses:
/// description, synonyms, glossary terms, tags, enrichment source, review
/// status, and AI-inference confidence.
structure BusinessMetadataOutput {
    /// Human-readable description of the table or column.
    description: String

    /// Alternative names or aliases.
    synonyms: StringList

    /// Associated business glossary terms.
    glossaryTerms: StringList

    /// Free-form classification tags.
    tags: StringList

    /// Origin of this metadata (e.g. AI-inferred, steward-specified, catalog-existing).
    enrichmentSource: String

    reviewStatus: ReviewStatus

    /// AI-inference confidence (0.0-1.0) for AI-generated metadata; absent or 0
    /// for steward-specified or catalog-existing metadata.
    confidence: Float
}

/// The primary-key definition reported for a table: its key columns plus the
/// source (e.g. discovered vs. steward-specified) and inference confidence.
structure PrimaryKeyOutput {
    /// Ordered column names composing the primary key.
    columns: StringList

    /// Origin of the key (e.g. discovered vs. steward-specified).
    source: String

    /// Inference confidence (0.0-1.0) for AI-inferred keys.
    confidence: Float
}

/// A foreign-key relationship reported for a table: the local column and the
/// target table/column it references, with the source and inference confidence.
structure ForeignKeyOutput {
    /// Local column holding the foreign-key reference.
    column: String

    /// Referenced table.
    targetTable: String

    /// Referenced column in the target table.
    targetColumn: String

    /// Origin of the key (e.g. discovered vs. steward-specified).
    source: String

    /// Inference confidence (0.0-1.0) for AI-inferred keys.
    confidence: Float

    /// Steward review state for an inferred relationship (#1088): PENDING_REVIEW,
    /// APPROVED, or REJECTED. Empty for authoritative keys (deterministic/steward)
    /// and keys predating review. Only APPROVED/authoritative keys reach the ontology.
    reviewStatus: String

    /// Datasource id of the target table when the relationship crosses a source
    /// boundary (#1088). Empty for a within-source key.
    targetDatasourceId: String

    /// Human-readable note of what an inferred relationship was inferred from,
    /// shown to the steward at review time (#1088).
    provenance: String
}

list ForeignKeyList {
    member: ForeignKeyOutput
}

/// Metadata describing a single column of a source table: its name, data type,
/// nullability, partition-key flag, description, business metadata, and any
/// sampled distinct values.
structure ColumnMetadata {
    /// Column name.
    @required
    name: String

    /// Column data type (source-native type string).
    @required
    dataType: String

    /// Whether the column permits null values.
    nullable: Boolean

    /// Whether the column is a partition key.
    isPartitionKey: Boolean

    /// Human-readable description of the column.
    description: String

    businessMetadata: BusinessMetadataOutput

    /// Sampled distinct values for low-cardinality categorical columns
    /// (capped, best-effort). Empty for high-cardinality, non-string, or
    /// unsampled columns. Used by the serve NL→SQL layer to hint the LLM
    /// with correct enum literals for WHERE clauses, and shown in the UI.
    distinctValues: DistinctValueList

    /// True when a re-scan found this column removed from the source; it is
    /// deleted on approve unless the steward keeps it. Absent/false otherwise.
    pendingDeletion: Boolean
}

list ColumnMetadataList {
    member: ColumnMetadata
}

/// Category of a source-owned field a re-scan found changed. Groups the
/// individual field changes so the review UI can present them by kind.
enum RescanChangeKind {
    /// Physical shape: data type, nullability, partition flag, storage format,
    /// location, or partition keys.
    SCHEMA

    /// Source-derived comment on the table or column.
    DESCRIPTION

    /// Primary key or foreign keys.
    CONSTRAINT

    /// Column distinct-value sample. Reserved: sampled values are data churn
    /// rather than a schema change, so the diff does not emit this today. Kept
    /// for a planned re-induction signal.
    SAMPLED_VALUES
}

/// One source-owned field that a re-scan changed vs. the last approved scan,
/// carrying both the old and new values for the steward's before/after view.
structure RescanFieldChange {
    /// Field name (e.g. "description", "data_type", "primary_key").
    @required
    field: String

    /// Which category of change this is.
    @required
    kind: RescanChangeKind

    /// Value at the last approved scan.
    old: String

    /// Value the latest re-scan discovered.
    new: String
}

list RescanFieldChangeList {
    member: RescanFieldChange
}

/// How a re-scan changed a column, relative to the last approved scan.
/// Wire values are lower-case to match what the diff has always emitted, so
/// naming them here is not a breaking change.
enum RescanColumnChangeStatus {
    /// Present in the fresh scan, absent from the last approved scan.
    ADDED = "added"

    /// Present in the last approved scan, gone from the source. Deleted on
    /// approve unless the steward keeps it.
    REMOVED = "removed"

    /// Present in both, but one or more source-owned fields differ.
    MODIFIED = "modified"
}

/// A column a re-scan added, removed, or modified, with its changed fields.
structure RescanColumnChange {
    /// Column name.
    @required
    name: String

    /// Whether the column was added, removed, or modified.
    @required
    status: RescanColumnChangeStatus

    /// Changed source-owned fields (populated for MODIFIED).
    fields: RescanFieldChangeList
}

list RescanColumnChangeList {
    member: RescanColumnChange
}

/// The old-vs-new breakdown of what a re-scan changed for a table, so a Data
/// Steward can compare against the last approved scan before approving. Present
/// only while the source is in RESCAN_REVIEW and this table actually changed.
structure RescanTableDiff {
    /// Changed table-level source-owned fields (description, keys, format, ...).
    tableFields: RescanFieldChangeList

    /// Per-column added / removed / modified breakdown.
    columns: RescanColumnChangeList
}

/// Technical metadata for a table: column count, partition keys, storage
/// format, and physical location.
structure TechnicalMetadataOutput {
    /// Number of columns in the table.
    columnCount: Integer

    /// Names of the table's partition-key columns.
    partitionKeys: StringList

    /// Storage/serialization format.
    format: String

    /// Physical storage location (e.g. S3 URI).
    location: String
}

/// Steward-supplied overrides applied to discovered metadata: description,
/// synonyms, glossary terms, and tags.
structure MetadataOverrides {
    /// Override description for the table or column.
    @length(max: 65536)
    description: String

    /// Override synonyms or aliases.
    synonyms: MetadataTermList

    /// Override business glossary terms.
    glossaryTerms: MetadataTermList

    /// Override classification tags.
    tags: MetadataTermList
}

/// Steward-supplied primary key. Replaces the table's primary key; an empty
/// columns list clears it. Stored with source = STEWARD_SPECIFIED.
structure PrimaryKeyInput {
    /// Column names composing the primary key; empty list clears it.
    @required
    columns: PrimaryKeyColumnList
}

/// Steward-supplied foreign key relationship. Stored with
/// source = STEWARD_SPECIFIED.
structure ForeignKeyInput {
    @required
    column: ColumnName

    /// Referenced table.
    @required
    @length(min: 1, max: 1024)
    targetTable: String

    /// Referenced column in the target table.
    @length(max: 1024)
    targetColumn: String

    /// Origin of the key. Preserved on a steward review so an approved inferred
    /// relationship keeps its AI_INFERRED provenance (#1088).
    @length(max: 256)
    source: String

    /// Steward review decision for an inferred relationship (#1088): APPROVED or
    /// REJECTED. Omitted for a plain steward-authored edit (treated as approved).
    @length(max: 32)
    reviewStatus: String

    /// Datasource id of the target table for a cross-source relationship (#1088).
    @length(max: 256)
    targetDatasourceId: String

    /// Provenance note, preserved across a review round-trip (#1088).
    @length(max: 4096)
    provenance: String
}

list ForeignKeyInputList {
    member: ForeignKeyInput
}

/// A summary record for a source table in list/get responses: identifiers,
/// database, column and approved-column counts, review status, and enrichment
/// source.
structure TableSummary {
    /// Unique table identifier (database.table format).
    @required
    tableId: String

    /// Table name.
    @required
    name: String

    /// Database the table belongs to.
    @required
    database: String

    /// Number of columns in the table.
    columnCount: Integer

    /// Number of columns with reviewStatus=APPROVED. Allows the UI to show
    /// approval progress (columnsApproved / columnCount) without fetching
    /// per-column detail.
    columnsApproved: Integer

    /// Number of columns the re-scan found removed from the source (retained,
    /// pending deletion on approval). Lets the list surface column-level removals
    /// in the Review status column.
    columnsPendingDeletion: Integer

    /// Number of inferred foreign keys on this table with
    /// ``reviewStatus=PENDING_REVIEW`` — relationships that a cross-source
    /// inference pass has proposed and a steward has not yet decided on.
    /// Non-zero on tables whose parent source is already ``APPROVED``
    /// signals that the source's Approve button has already been clicked
    /// but a later cross-source pass has since found new relationships to
    /// review; the steward can drill in per-table and use per-relationship
    /// review (``PATCH /keys``) or per-table Approve to settle them.
    /// Absent when zero to keep response bodies small.
    pendingRelationships: Integer

    @required
    reviewStatus: ReviewStatus

    /// Origin of the table's business metadata.
    enrichmentSource: String

    /// True when a re-scan found this table removed from the source; it is
    /// deleted on approve unless the steward keeps it. Absent/false otherwise.
    pendingDeletion: Boolean

    /// True when this table was created by the re-scan under review (net-new
    /// since the last approved scan). Derived from the re-scan backup; not
    /// persisted; absent outside RESCAN_REVIEW.
    added: Boolean

    /// Human-readable warning that the table cannot be queried through the
    /// source's execution engine, even though it was discovered. Set on
    /// Athena-federated sources when the table name or a column name contains a
    /// character Athena federation cannot address: a non-ASCII identifier,
    /// punctuation such as `#`, `-` or `$`, or a space. Derived at list time
    /// from the stored names; not persisted. Absent when the table is fully
    /// addressable.
    queryWarning: String
}

list TableSummaryList {
    member: TableSummary
}

list StringList {
    member: String
}

/// Values sampled from a customer's table. They are row data, not metadata,
/// so generated clients keep them out of logs.
@sensitive
list DistinctValueList {
    member: String
}

/// Source identifier. Server-minted (a UUID today); letters, digits, hyphens
/// and underscores only, matching the check every source route applies.
@length(min: 1, max: 128)
@pattern("^[A-Za-z0-9_-]+$")
string SourceId

/// Steward-supplied synonyms, glossary terms or tags for a table or column.
/// Input-only (responses use StringList, which also carries catalog data). The
/// count bound is generous: the handler stores the list as given.
@length(max: 1000)
list MetadataTermList {
    member: MetadataTerm
}

/// A single synonym, glossary term or tag.
@length(max: 1024)
string MetadataTerm

/// Column names composing a steward-supplied primary key; an empty list
/// clears it. Each name must already exist on the table. The count bound sits
/// above the column-count limit of every supported engine.
@length(max: 2000)
list PrimaryKeyColumnList {
    member: PrimaryKeyColumnName
}

/// Name of an existing column on the table.
@length(min: 1, max: 1024)
string PrimaryKeyColumnName

/// Bedrock inference profile or foundation model ARN.
@pattern("^arn:(aws|aws-us-gov):bedrock:[a-z0-9-]*:[0-9]*:(inference-profile|foundation-model)/.+$")
@length(min: 20, max: 2048)
string BedrockModelArn

/// Extraction mode — mirrors ExtractionMode in constants.py.
enum ExtractionMode {
    /// Extract documents in a single continuous pass.
    CONTINUOUS = "continuous"

    /// Extract documents as separated units.
    SEPARATED = "separated"
}

/// How a PDF's page content is turned into text.
///
/// `EMBEDDED_TEXT` reads the text layer the PDF carries. On a drawing or a
/// drawing-heavy page that layer can hold bare numbers without their labels, or
/// nothing at all. `VISION_LLM` has a multimodal model read each rendered page,
/// and is billed per page.
enum PdfTextExtraction {
    /// Read the PDF's own text layer only. Cheapest; loses visual meaning.
    EMBEDDED_TEXT = "embedded_text"

    /// Render every page and interpret it with a multimodal LLM. Highest fidelity
    /// for drawings and spec tables; billed per page.
    VISION_LLM = "vision_llm"
}

/// How much authority an ontology has over unstructured extraction, mirroring
/// graphrag-toolkit's ontology_authority. Applied as a constraint on the entity
/// and relationship types the extractor emits.
enum OntologyAuthority {
    /// Adopt the ontology's names for the terms it declares; keep facts it does
    /// not cover. The default when an ontology is selected.
    ALIGN = "align"

    /// Additionally drop facts that do not conform to the ontology — unknown
    /// entity/relationship types, or values failing a declared datatype,
    /// domain or range.
    STRICT = "strict"
}

/// Optional ontology that guides unstructured (DOCUMENTS) extraction. When set,
/// the kg-build task downloads the referenced Turtle and passes it to graphrag's
/// ExtractionConfig(ontology=...), steering (align) or constraining (strict) the
/// entity/relationship types emitted. Coexists with preferredEntityClassifications
/// and inferEntityClassifications: an explicit preferred list still wins, and
/// corpus inference (when enabled) runs in extend rather than replace mode so it
/// does not discard the ontology's seeded classes — graphrag only rejects
/// combining an ontology with replace-mode inference.
structure OntologyGuide {
    /// Key of the ontology Turtle (.ttl) the user supplied for this source,
    /// under this namespace's own upload prefix (what GetDocumentUploadUrls
    /// produces) — i.e. "{namespaceId}/raw/{uploadId}/{filename}". Rejected
    /// with 400 if it names another namespace's prefix or a full s3:// URI;
    /// kg-build downloads it at ingest and hands it to graphrag.
    @required
    @length(min: 1, max: 2048)
    ontologyS3Uri: String

    /// How much authority the ontology has over extraction. Defaults to "align"
    /// when omitted.
    authority: OntologyAuthority
}

/// Configuration for document extraction behaviour.
structure ExtractionConfig {
    extractionMode: ExtractionMode

    /// How PDF page content becomes text. Defaults to `EMBEDDED_TEXT`.
    ///
    /// The model used for `VISION_LLM` is set by the deployment, not per source.
    /// Bedrock checks access to it when ingestion first invokes it, not at deploy
    /// time.
    pdfTextExtraction: PdfTextExtraction

    /// Whether to use Bedrock batch inference for extraction.
    useBatchInference: Boolean

    /// Whether to version extracted documents.
    enableVersioning: Boolean

    /// Whether to extract propositions from chunks.
    enablePropositionExtraction: Boolean

    /// Explicit entity-class vocabulary handed to the extraction LLM. When
    /// non-empty, overrides both graphrag's hardcoded news/finance defaults
    /// AND the corpus-inferred fallback — the exact labels supplied here are
    /// the ones the extractor uses to type entities. Case-sensitive, spaced
    /// (e.g. "Policy", "Claim", "Loss Ratio"). Leave empty to fall back to
    /// inferEntityClassifications.
    preferredEntityClassifications: EntityClassificationList

    /// Whether to derive the entity-class vocabulary from this corpus at ingest
    /// start rather than inheriting graphrag's hardcoded news/finance defaults
    /// ("Company", "Sports Team", "Creative Work", …). Ignored when
    /// preferredEntityClassifications is set. Defaults to true.
    inferEntityClassifications: Boolean

    /// Explicit TOPIC vocabulary handed to the extraction LLM. Topics are the
    /// thematic groupings chunks are assigned to — they become ``__Topic__``
    /// nodes and are later induced as ``skos:Concept`` — as distinct from
    /// preferredEntityClassifications, which types the entities themselves
    /// (``__Entity__.class``, induced as ``owl:Class``).
    ///
    /// The extractor prefers a listed topic when one matches the content in
    /// meaning and specificity, and invents a name otherwise, so this is a
    /// steer rather than a closed set. Case-sensitive, spaces allowed
    /// (e.g. "Black Tie Gala", "Everyday Elegance").
    ///
    /// Leave empty (the default) to let the extractor name every topic from the
    /// chunk text. There is deliberately no ``inferTopics`` flag: the toolkit
    /// has no topic equivalent of the entity-classification inference pass, so
    /// an empty list already *is* "let the model decide".
    preferredTopics: TopicList

    /// Whether to route every PDF through Amazon Textract's AnalyzeDocument
    /// with TABLES feature (instead of unstructured.partition_pdf strategy=
    /// "fast", which does not detect tables). Preserves row/column structure
    /// through preprocessing so a statistical table survives as facts, not
    /// prose. Costs materially more per page than DetectDocumentText; leave
    /// off for prose-dominant corpora. Defaults to false.
    enableTableExtraction: Boolean

    /// Chunk size (in tokens) for the SentenceSplitter that splits staged
    /// documents into extraction/embedding units. Larger values keep more
    /// context (a full table row + header, a full policy clause) in one
    /// chunk. **`0` means "use the graphrag-toolkit default (256)"** — the
    /// sentinel that survives the state-machine → ECS env-var pipe without
    /// a special-cased missing-field state. Set a positive value (e.g. 1024
    /// for dense/tabular corpora) to override.
    @range(min: 0, max: 4096)
    chunkSize: Integer

    /// Overlap (in tokens) between consecutive chunks. **`0` means "use the
    /// graphrag-toolkit default (25)"**. Ignored unless chunkSize > 0.
    @range(min: 0, max: 512)
    chunkOverlap: Integer

    /// Whether to delete previous document versions on re-ingest.
    deletePrevVersions: Boolean

    bedrockModelArn: BedrockModelArn

    /// Optional ontology-guided extraction (T0). Absent means no ontology
    /// guidance and extraction behaves exactly as before. See OntologyGuide.
    ontologyGuide: OntologyGuide
}

/// A user-supplied list of entity classifications. Members must be non-empty
/// after trim; empty strings are dropped by the API.
@length(min: 0, max: 100)
list EntityClassificationList {
    member: EntityClassification
}

@length(min: 1, max: 128)
string EntityClassification

/// A user-supplied list of preferred topic names. Members must be non-empty
/// after trim; empty strings are dropped by the API.
@length(min: 0, max: 100)
list TopicList {
    member: Topic
}

/// A topic name. Longer than EntityClassification because editorial topic names
/// are phrases ("Black Tie Gala Dress Code"), not single labels.
@length(min: 1, max: 256)
string Topic

list S3PrefixList {
    member: S3Prefix
}

/// Type of per-file preprocessing issue.
enum PreprocessingIssueType {
    /// The file was skipped during preprocessing or dropped by content screening.
    SKIPPED = "skipped"

    /// The file errored during preprocessing. Also covers a file that was
    /// ingested with pages missing; the reason names those pages.
    ERROR = "error"
}

/// A single file-level preprocessing issue recorded during ingestion.
structure PreprocessingIssue {
    /// Name of the file the issue applies to.
    @required
    filename: String

    @required
    type: PreprocessingIssueType

    /// Human-readable explanation of the issue.
    @required
    reason: String
}

list PreprocessingIssueList {
    member: PreprocessingIssue
}

/// A single file to upload, identified by filename and MIME content type.
structure UploadFileRequest {
    /// Name of the file to upload.
    @required
    @length(min: 1, max: 1024)
    filename: String

    /// MIME content type of the file.
    @required
    @length(min: 1, max: 256)
    contentType: String
}

list UploadFileRequestList {
    member: UploadFileRequest
}

/// A pre-signed S3 PUT URL for a single file.
structure UploadUrl {
    /// Name of the file this URL is for.
    @required
    filename: String

    /// Pre-signed S3 PUT URL for uploading the file.
    @required
    uploadUrl: PresignedUrl
}

list UploadUrlList {
    member: UploadUrl
}

// =============================================================================
// Enums
// =============================================================================
/// Top-level category of a unified source.
enum SourceType {
    /// A structured database source.
    DATABASE

    /// An unstructured documents source.
    DOCUMENTS
}

/// Specific connector sub-type within a source category.
enum SourceSubType {
    /// Structured: AWS Glue Data Catalog database
    GLUE_DATABASE

    /// Structured: JDBC-connected relational database
    JDBC_DATABASE

    /// Structured: customer-authored AWS Athena Query Federation SDK connector
    /// (a Lambda in the customer's account), registered as a Lambda-backed
    /// Athena data catalog and queried through Athena
    CUSTOM_CONNECTOR

    /// Structured: a Databricks SQL Warehouse, reached through the connector
    /// this service deploys and operates itself. Like CUSTOM_CONNECTOR it is a
    /// Lambda-backed Athena data catalog, but the connector is ours rather than
    /// the customer's: one Lambda per deployment serves every such source,
    /// selecting each source's workspace and credential from the Athena catalog
    /// name it is invoked under.
    DATABRICKS_SQL_WAREHOUSE

    /// Structured: an RDF graph store queried natively over SPARQL 1.1 (e.g.
    /// Amazon Neptune). NL→SPARQL executes directly against the source endpoint;
    /// no Glue catalog and no schema scan — the ontology is imported separately.
    /// The engine is `SparqlConfiguration.store`, not a further sub-type.
    RDF_SPARQL

    /// Unstructured: S3 bucket prefix
    S3

    /// Unstructured: direct file upload
    LOCAL_UPLOAD
}

/// Unified lifecycle status for all source types.
enum SourceStatus {
    /// Source registered, pipeline not yet started
    REGISTERED

    /// Pipeline is running (schema discovery or document ingestion)
    SCANNING

    /// LLM entity extraction in progress (document sources only)
    SCANNING_ENTITY_EXTRACTION

    /// Knowledge graph build in progress (document sources only)
    SCANNING_KG_BUILD

    /// AI metadata enrichment in progress (database sources only)
    ENRICHING

    /// Enrichment complete, awaiting human review (database sources only)
    PENDING_REVIEW

    /// A re-scan of an already-APPROVED source detected changes that are
    /// awaiting steward review. Distinct from PENDING_REVIEW (initial
    /// enrichment) so the UI can show "approved source, N changes to review"
    /// and so downstream consumers that gate on APPROVED treat the source as
    /// not-currently-approved while its drift is under review. On approve the
    /// source returns to APPROVED; on reject it returns to APPROVED unchanged.
    /// (database sources only)
    RESCAN_REVIEW

    /// Bulk approve in progress — async worker is writing DataZone revisions
    /// (database sources only)
    APPROVING

    /// Async bulk approve worker failed; client may retry by calling
    /// ApproveSource again (database sources only)
    APPROVAL_FAILED

    /// Bulk reject in progress — async worker is writing DataZone revisions
    /// (database sources only)
    REJECTING

    /// Async bulk reject worker failed; client may retry by calling
    /// RejectSource again (database sources only)
    REJECTION_FAILED

    /// Processing completed successfully (document sources)
    COMPLETED

    /// All tables reviewed and approved (database sources only)
    APPROVED

    /// Bulk reject completed — the source and all its tables/columns are
    /// rejected. Terminal: no further review transitions are allowed; the
    /// steward must re-onboard a new source (database sources only)
    REJECTED

    /// Processing failed
    SCAN_FAILED

    /// A stop was accepted and the stopped run's data is being removed.
    /// Answers keep coming from the last completed run. Rescan and delete wait
    /// until the stop ends (document sources only).
    STOPPING

    /// The ingestion was stopped and the stopped run's data was verified
    /// removed. Data from earlier completed runs is kept (document sources
    /// only).
    SCAN_STOPPED

    /// The stopped run's data could not be removed. Answers keep coming from
    /// the last completed run. Stop again to retry the removal, or delete the
    /// source (document sources only).
    STOP_FAILED

    /// Deletion in progress
    DELETING

    /// Fully deleted
    DELETED

    /// Deletion failed
    DELETE_FAILED
}

/// What triggered a scan job. INITIAL is the first scan on connect; MANUAL is a
/// user-initiated rescan; SCHEDULED and EVENT are automated rescans.
enum ScanTrigger {
    /// First scan, run when the source was connected.
    INITIAL

    /// User-initiated rescan (UI or API).
    MANUAL

    /// Rescan fired by a configured recurring schedule.
    SCHEDULED

    /// Rescan fired by a matched upstream event rule.
    EVENT
}

/// Status of a database scan job execution.
enum SourceScanJobStatus {
    /// Scan job is running.
    IN_PROGRESS

    /// Scan job is discovering tables and schema.
    DISCOVERING

    /// Scan job is enriching metadata.
    ENRICHING

    /// Scan job completed successfully.
    COMPLETED

    /// Scan job failed.
    FAILED

    /// Scan job was cancelled.
    CANCELLED
}

/// Kind of entry in a source's scan history. A row with no explicit type is a
/// SCAN (the scan-job rows written before review events existed carry none).
enum ScanJobEventType {
    /// A discovery/enrichment scan of the source.
    SCAN

    /// A steward approve/reject decision (including re-scan approve/reject).
    REVIEW
}

// =============================================================================
// Core structures — shared across multiple operations
// =============================================================================
/// Summary representation of a unified source (used in list responses).
/// Contains only the fields common to all source types.
structure SourceSummary {
    /// Unique source identifier.
    @required
    sourceId: String

    @required
    namespaceId: Uuid

    /// Display name of the source.
    @required
    name: String

    @required
    sourceType: SourceType

    @required
    sourceSubType: SourceSubType

    @required
    status: SourceStatus

    /// Timestamp when the source was created.
    @required
    createdAt: Timestamp

    /// Timestamp when the source was last updated.
    updatedAt: Timestamp

    /// Number of tables discovered in the most recent scan (DATABASE sources only).
    tablesDiscovered: Integer
}

list SourceSummaryList {
    member: SourceSummary
}

// ── Create structures ─────────────────────────────────────────────────────────
/// Top-level create request. Exactly one of databaseSource or documentSource
/// must be set, matching the sourceType discriminator.
structure CreateSourceInput {
    @required
    sourceType: SourceType

    /// Required when sourceType = DATABASE.
    databaseSource: CreateDatabaseSourceInput

    /// Required when sourceType = DOCUMENTS.
    documentSource: CreateDocumentSourceInput

    /// Optional idempotency token. A retry with the same token and the same
    /// parameters within 24 hours returns the original result instead of creating
    /// a duplicate; reusing the token with different parameters is rejected with
    /// ConflictError (409).
    // The operation binds this whole structure as its HTTP payload, so the
    // token has to live here to travel in the JSON body. Smithy only honours
    // @idempotencyToken on top-level input members (generated clients will not
    // auto-fill it here); it is kept to mark the member's semantics.
    @idempotencyToken
    @suppress(["IdempotencyTokenIgnored"])
    clientToken: ClientToken
}

/// Database source creation fields.
/// Exactly one of glueConfiguration, jdbcConfiguration, customConnectorConfiguration,
/// databricksSqlWarehouseConfiguration or sparqlConfiguration must be provided — it
/// selects the sub-type.
structure CreateDatabaseSourceInput {
    @required
    name: DisplayName

    /// Glue Data Catalog config. Required for GLUE_DATABASE sub-type.
    glueConfiguration: GlueConfiguration

    /// JDBC connection config. Required for JDBC_DATABASE sub-type.
    jdbcConfiguration: JdbcConfiguration

    /// Custom Athena federation connector config. Required for the
    /// CUSTOM_CONNECTOR sub-type.
    customConnectorConfiguration: CustomConnectorConfiguration

    /// Databricks SQL Warehouse config. Required for the
    /// DATABRICKS_SQL_WAREHOUSE sub-type.
    databricksSqlWarehouseConfiguration: DatabricksSqlWarehouseConfiguration

    /// RDF/SPARQL graph store config. Required for the RDF_SPARQL sub-type.
    /// Registration verifies reachability only; enrichment does not apply.
    sparqlConfiguration: SparqlConfiguration

    /// Enable AI-powered business metadata enrichment (descriptions,
    /// synonyms, glossary terms, tags). Defaults to true. When false the
    /// scan pipeline skips the enrichment step and the source transitions
    /// directly from SCANNING to PENDING_REVIEW with discovered technical
    /// metadata only.
    metadataEnrichmentEnabled: Boolean
}

/// Document source creation fields.
/// For S3 sources: provide sourceBucketArn (and optionally s3Prefixes, roleArn).
/// For upload sources: provide uploadId from GetSourceUploadUrls; the ingest
/// prefix is derived server-side as {namespaceId}/raw/{uploadId}/ and any
/// caller-supplied s3Prefixes is ignored.
structure CreateDocumentSourceInput {
    @required
    name: DisplayName

    /// S3 key prefixes to ingest. Used only for the S3 sub-type, where they
    /// point into the caller-owned sourceBucketArn. Ignored for upload sources,
    /// whose prefix is derived server-side from uploadId.
    @length(max: 1000)
    s3Prefixes: S3PrefixList

    /// Server-issued upload session identifier returned by GetSourceUploadUrls.
    /// Required for the upload sub-type; the ingest prefix is reconstructed as
    /// {namespaceId}/raw/{uploadId}/ so a caller cannot redirect ingestion at
    /// another namespace's objects.
    uploadId: Uuid

    /// ARN of the S3 bucket. Required for S3 sub-type.
    sourceBucketArn: S3BucketArn

    /// IAM role for cross-account S3 access.
    roleArn: IamRoleArn

    extractionConfig: ExtractionConfig
}

/// Create source response.
structure CreateSourceOutput {
    /// Unique identifier of the newly created source.
    @required
    sourceId: String

    @required
    status: SourceStatus

    /// Identifier of the scan job started for the source, if any.
    scanJobId: String

    /// Timestamp when the source was created.
    @required
    createdAt: Timestamp
}

// ── Get structures ────────────────────────────────────────────────────────────
/// Full source record returned by GetSource.
/// Uses sourceType as a discriminator — branch on it to access type-specific detail:
///   DATABASE  → databaseDetails is populated; documentDetails is absent.
///   DOCUMENTS → documentDetails is populated; databaseDetails is absent.
structure GetSourceOutput {
    /// Unique source identifier.
    @required
    sourceId: String

    @required
    namespaceId: Uuid

    /// Display name of the source.
    @required
    name: String

    @required
    sourceType: SourceType

    @required
    sourceSubType: SourceSubType

    @required
    status: SourceStatus

    /// Timestamp when the source was created.
    @required
    createdAt: Timestamp

    /// Timestamp when the source was last updated.
    updatedAt: Timestamp

    /// Populated when sourceType = DATABASE. Absent for DOCUMENTS sources.
    databaseDetails: DatabaseSourceDetail

    /// Populated when sourceType = DOCUMENTS. Absent for DATABASE sources.
    documentDetails: DocumentSourceDetail
}

/// Type-specific detail for DATABASE sources.
structure DatabaseSourceDetail {
    glueConfiguration: GlueConfiguration

    jdbcConfiguration: JdbcConfiguration

    /// Populated for the CUSTOM_CONNECTOR sub-type; absent otherwise.
    customConnectorConfiguration: CustomConnectorConfiguration

    /// Populated for the DATABRICKS_SQL_WAREHOUSE sub-type; absent otherwise.
    databricksSqlWarehouseConfiguration: DatabricksSqlWarehouseConfiguration

    /// Populated for the RDF_SPARQL sub-type; absent otherwise.
    sparqlConfiguration: SparqlConfiguration

    /// Whether AI-powered business metadata enrichment runs for this source.
    /// Set at creation time and persisted with the source record. When false
    /// the scan pipeline skips the enrichment step and the source transitions
    /// from SCANNING straight to PENDING_REVIEW.
    metadataEnrichmentEnabled: Boolean

    /// Preferred execution engine for single-source queries against this source.
    /// Read-only and system-set at creation: `JDBC` for direct (low-latency)
    /// execution, set only for engines with an implemented direct dialect
    /// (PostgreSQL/Redshift today); otherwise `ATHENA` (native Glue, and JDBC
    /// engines without a direct path yet). The consumption layer overrides this
    /// to Athena for any query spanning multiple sources.
    queryEngine: QueryEngine

    /// Number of tables discovered in the most recent scan.
    tablesDiscovered: Integer

    /// Number of tables with reviewStatus=APPROVED.
    tablesApproved: Integer

    /// Identifier of the most recent scan job.
    lastScanJobId: String

    /// Timestamp of the most recent scan.
    lastScanAt: Timestamp

    /// Name of the Glue Connection that backs Athena federated queries
    /// for this data source. Read-only and system-managed: populated
    /// only for JDBC sub-types (PostgreSQL, MySQL, Redshift, Oracle, SQL
    /// Server, Snowflake) on first scan and removed when the source is
    /// deleted. Null for S3/Iceberg-backed Glue databases — those are
    /// queried via Athena's native AwsDataCatalog.
    ///
    /// To query the source via Athena, pair this with the namespace's
    /// `athenaWorkgroupName` and the `athenaDataCatalogName` below. See
    /// the Athena Queryability section of `packages/sources/README.md`
    /// for examples.
    glueConnectionName: String

    /// Name of the Athena data catalog registered for this source. Read-only
    /// and system-managed, derived from `{resource-prefix}ds_{sourceId}`. Null
    /// for S3/Iceberg-backed Glue databases, which are queried through Athena's
    /// native `AwsDataCatalog`.
    ///
    /// The addressing differs by sub-type, because the two catalogs are not the
    /// same kind of object:
    ///
    /// - JDBC sub-types: a managed Glue federated catalog, NESTED under
    ///   `AwsDataCatalog`, and equal to `glueConnectionName`. Query it as
    ///   `AwsDataCatalog.<athenaDataCatalogName>.<schema>.<table>`.
    /// - CUSTOM_CONNECTOR: a LAMBDA-type Athena catalog bound to the customer's
    ///   connector Lambda. It is a TOP-LEVEL catalog, not nested, so query it as
    ///   `<athenaDataCatalogName>.<databaseName>.<table>`.
    /// - DATABRICKS_SQL_WAREHOUSE: also a TOP-LEVEL LAMBDA-type catalog, addressed
    ///   the same way, but bound to the ONE connector Lambda this deployment
    ///   operates — every such catalog in the environment shares that handler ARN,
    ///   and the catalog name is what selects the source's workspace and
    ///   credential. `databaseName` is the Unity Catalog schema.
    ///
    /// Run the query inside the namespace's Athena workgroup (see
    /// NamespaceDetail.athenaWorkgroupName).
    athenaDataCatalogName: String

    /// Recurring rescan schedule for this source, if configured. Absent when no
    /// schedule has been set.
    rescanSchedule: RescanSchedule

    /// Event-driven rescan configuration for this source, if configured. Absent
    /// when event-driven rescans have never been set.
    eventRescan: EventRescanConfig
}

/// Event-driven rescan configuration for a DATABASE source. When enabled (Glue
/// sources only), upstream Glue Data Catalog changes to the source's database
/// automatically trigger an EVENT-trigger rescan; the schema-diff keeps it
/// non-destructive and repeated events are coalesced.
structure EventRescanConfig {
    /// Whether event-driven rescans are currently active.
    @required
    enabled: Boolean
}

/// A recurring rescan cadence for a DATABASE source, backed by an EventBridge
/// schedule. When enabled, the source is automatically re-scanned on the given
/// cadence (a SCHEDULED-trigger rescan); the schema-diff keeps it
/// non-destructive.
structure RescanSchedule {
    /// Whether the recurring rescan is currently active.
    @required
    enabled: Boolean

    /// EventBridge schedule expression, e.g. "rate(1 day)" or
    /// "cron(0 3 * * ? *)". Required when enabled.
    scheduleExpression: String

    /// IANA timezone the cron expression is evaluated in (e.g.
    /// "America/New_York"). Defaults to UTC when omitted.
    timezone: String
}

/// Identifier of one document ingestion run, as a lower-case canonical UUID.
/// Create and rescan allocate random (version 4) run IDs. A queue message
/// written before run IDs existed is adopted under a name-based (version 5)
/// UUID derived from its message ID, so every UUID version is accepted.
@pattern("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
@length(min: 36, max: 36)
string IngestionRunId

/// Type-specific detail for DOCUMENTS sources.
structure DocumentSourceDetail {
    /// S3 key prefixes ingested for this source.
    s3Prefixes: S3PrefixList

    sourceBucketArn: S3BucketArn

    roleArn: IamRoleArn

    extractionConfig: ExtractionConfig

    /// Ingestion run this source currently owns: run 1 at create, a new run
    /// on each rescan. A client that acts on a running ingestion sends this
    /// value back so that the request cannot apply to a later run.
    currentRunId: IngestionRunId

    /// Per-source ingestion generation, 1 at create and incremented by each
    /// rescan. Paired with currentRunId to identify one run exactly.
    @range(min: 1)
    ingestionGeneration: Long

    /// Total number of files considered for ingestion.
    filesTotal: Integer

    /// Number of files skipped during preprocessing or dropped by content screening.
    filesSkipped: Integer

    /// Number of files that errored during preprocessing.
    filesErrored: Integer

    /// Error message if processing failed.
    errorMessage: String

    /// Per-file preprocessing issues recorded during ingestion.
    preprocessingIssues: PreprocessingIssueList

    /// Distinct source documents opened for chunk extraction by the KG build,
    /// read from the per-source metrics record (PK=METRICS#{ns}, SK=KGBUILD#{ds}).
    /// Null until the KG build has run and written metrics.
    documentsProcessed: Integer

    /// Count of LLM extraction prompts run on chunks (topic + proposition each
    /// fire once per chunk, so this is ~= extractors x chunks; NOT distinct).
    /// Null until the KG build has run.
    chunksLLM: Integer

    /// Distinct chunks whose embeddings were written to the OSS chunk vector
    /// index. Bounded by the true chunk count. Null until the KG build has run.
    chunksEmbed: Integer

    /// Distinct chunk nodes inserted into the Neptune graph. Bounded by the true
    /// chunk count. Null until the KG build has run.
    chunksGraph: Integer
}

// =============================================================================
// Operations
// =============================================================================
// ── Source CRUD ───────────────────────────────────────────────────────────────
/// List all sources in a namespace across all source types.
@http(method: "GET", uri: "/namespaces/{namespaceId}/sources")
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "items")
operation ListSources {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Filter by source type (DATABASE or DOCUMENTS).
        @httpQuery("sourceType")
        sourceType: SourceType

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of items to return per page.
        @httpQuery("maxResults")
        @range(min: 1, max: 100)
        maxResults: Integer
    }

    output := with [PaginatedOutput] {
        /// Page of source summaries.
        @required
        items: SourceSummaryList
    }
}

/// Create a new source.
/// The body must contain sourceType plus exactly one of:
///   databaseSource  — when sourceType = DATABASE
///   documentSource  — when sourceType = DOCUMENTS
@http(method: "POST", uri: "/namespaces/{namespaceId}/sources")
operation CreateSource {
    input: CreateSourceOperationInput
    output: CreateSourceOperationOutput
    errors: [
        ConflictError
    ]
}

@input
structure CreateSourceOperationInput {
    @required
    @httpLabel
    namespaceId: Uuid

    @required
    @httpPayload
    body: CreateSourceInput
}

@output
structure CreateSourceOperationOutput {
    @required
    @httpPayload
    body: CreateSourceOutput
}

/// Get a single source by ID.
@http(method: "GET", uri: "/namespaces/{namespaceId}/sources/{sourceId}")
@readonly
operation GetSource {
    input: GetSourceOperationInput
    output: GetSourceOperationOutput
}

@input
structure GetSourceOperationInput {
    @required
    @httpLabel
    namespaceId: Uuid

    /// Identifier of the source to fetch.
    @required
    @httpLabel
    sourceId: SourceId
}

@output
structure GetSourceOperationOutput {
    @required
    @httpPayload
    body: GetSourceOutput
}

/// Delete a source and all associated data.
@http(method: "DELETE", uri: "/namespaces/{namespaceId}/sources/{sourceId}")
operation DeleteSource {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to delete.
        @required
        @httpLabel
        sourceId: SourceId
    }

    output := {
        /// Identifier of the deleted source.
        sourceId: String

        status: SourceStatus
    }
}

/// Stop the running ingestion of a document source.
///
/// The request names the exact run the caller observed (`currentRunId` and
/// `ingestionGeneration` from GetSource), so a stop sent late cannot stop a
/// later run: it returns 409 with `code: RUN_CHANGED` instead. The stop is
/// recorded before the workflow is stopped, so no later write of the stopped
/// run changes the source. The response is `202` with `status: STOPPING`.
/// The source then moves to `SCAN_STOPPED` once the stopped run's data is
/// verified removed, or to `STOP_FAILED` if the removal fails. Data from
/// earlier completed runs is kept, and answers keep coming from the last
/// completed run during the removal and after it.
///
/// `clientRequestToken` makes the call safe to retry: the same token with the
/// same run returns the same response, and the same token with a different
/// run returns 409 `IDEMPOTENCY_TOKEN_REUSED`. Once a stop of a run is
/// accepted, any stop that names the same run continues it, whatever the
/// token: it completes a stop whose request failed part-way, restarts the
/// removal of a `STOPPING` or `STOP_FAILED` source, and returns 202 for a run
/// that is already `SCAN_STOPPED`.
///
/// The other 409 code is `EXECUTION_NOT_READY` (the ingestion has not
/// registered its workflow yet; retry). A 409 without a code means the source
/// has nothing to stop, is not a document source, or is being deleted. A 500
/// is safe to retry.
@http(method: "POST", uri: "/namespaces/{namespaceId}/sources/{sourceId}/stop", code: 202)
operation StopSourceIngestion {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the document source whose ingestion should stop.
        @required
        @httpLabel
        sourceId: SourceId

        /// The run the caller observed, from `documentDetails.currentRunId`.
        @required
        expectedRunId: IngestionRunId

        /// The generation the caller observed, from
        /// `documentDetails.ingestionGeneration`. At most 2^53 - 1, the
        /// largest integer a JavaScript client can send exactly.
        @required
        @range(min: 1, max: 9007199254740991)
        expectedGeneration: Long

        /// Idempotency token for this stop request. Reuse it only to retry
        /// the same request.
        @required
        clientRequestToken: Uuid
    }

    output := {
        /// Identifier of the source.
        @required
        sourceId: String

        /// `STOPPING`: the stop of this run is accepted. It names the
        /// accepted stop, not the source's current status, which GetSource
        /// returns (a replay can find the source already `SCAN_STOPPED`).
        @required
        status: SourceStatus

        /// The run accepted for stopping.
        @required
        runId: IngestionRunId

        /// The generation accepted for stopping.
        @required
        generation: Long
    }

    // The 409 body carries its reason in ConflictError's `code` member
    // (RUN_CHANGED, IDEMPOTENCY_TOKEN_REUSED, EXECUTION_NOT_READY) next to
    // `error`. The response names the shape in `X-Amzn-ErrorType: ConflictError`,
    // which a restJson1 client reads before the body `code`, so the client
    // raises a ConflictError whose `code` is the reason.
    errors: [
        ConflictError
    ]
}

/// Re-trigger the scan/ingestion pipeline for an existing source.
@http(method: "POST", uri: "/namespaces/{namespaceId}/sources/{sourceId}/rescan")
operation RescanSource {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to rescan.
        @required
        @httpLabel
        sourceId: SourceId

        /// Acknowledge that starting this re-scan discards an open re-scan
        /// review. Required only when the source is in RESCAN_REVIEW: a fresh
        /// re-scan re-diffs against the last APPROVED state, so any review
        /// decisions or edits made inside the open review window are lost.
        /// Omitting it in that state returns 409 rather than silently
        /// discarding the review. Ignored from every other status, where a
        /// re-scan discards nothing.
        confirmDiscardOpenReview: Boolean

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original result instead of
        /// starting another scan; reusing the token with different parameters
        /// is rejected with ConflictError (409).
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Identifier of the rescanned source.
        sourceId: String

        status: SourceStatus
    }

    errors: [
        ConflictError
    ]
}

/// Update mutable metadata fields on an existing source (DATABASE only).
@http(method: "PUT", uri: "/namespaces/{namespaceId}/sources/{sourceId}/metadata")
operation UpdateSourceMetadata {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to update.
        @required
        @httpLabel
        sourceId: SourceId

        name: DisplayName

        glueConfiguration: GlueConfiguration

        jdbcConfiguration: JdbcConfiguration

        customConnectorConfiguration: CustomConnectorConfiguration

        /// RDF_SPARQL policy update. Supply the current full configuration with
        /// the desired allowedPredicates and predicatePolicy. Connection fields,
        /// authentication and dataNamedGraph must remain unchanged.
        /// A policy change pauses queries until reachability re-verification succeeds.
        sparqlConfiguration: SparqlConfiguration

        // No databricksSqlWarehouseConfiguration, deliberately. A Databricks
        // source's connection facts are written TWICE at create — on the record
        // and into the connector's SSM parameter, which is what the connector
        // reads — so accepting an edit here would need the two writes to be
        // transactional or leave the copies able to disagree, with the
        // parameter's winning silently. Correcting a wrong HTTP path or a
        // rotated secret ARN therefore means delete and re-create.
        //
        /// Whether AI-powered metadata enrichment runs for this source.
        metadataEnrichmentEnabled: Boolean
    }

    output := {
        /// Identifier of the updated source.
        @required
        sourceId: String

        @required
        status: SourceStatus

        /// Timestamp when the source was last updated.
        @required
        updatedAt: Timestamp
    }
}

/// Generate pre-signed S3 upload URLs for DOCUMENTS sources (upload flow).
///
/// Takes no clientToken: it writes no record. Each call mints a fresh uploadId
/// and URLs; an abandoned set simply expires, so a retry is harmless.
@http(method: "POST", uri: "/namespaces/{namespaceId}/sources/upload-urls", code: 200)
operation GetSourceUploadUrls {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Files to generate pre-signed upload URLs for.
        @required
        @length(min: 1, max: 100)
        files: UploadFileRequestList
    }

    output := {
        @required
        uploadId: Uuid

        @required
        s3Prefix: S3Prefix

        /// Pre-signed S3 PUT URLs, one per requested file.
        @required
        uploadUrls: UploadUrlList

        /// Seconds until the generated URLs expire.
        @required
        expiresIn: Integer
    }
}

// ── Table operations (DATABASE sources) ──────────────────────────────────────
/// List tables discovered for a DATABASE source with enrichment/review summary.
@http(method: "GET", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables")
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "items")
operation ListSourceTables {
    input := with [PaginatedInput] {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source whose tables to list.
        @required
        @httpLabel
        sourceId: SourceId

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of items to return per page (default and maximum 50,
        /// the catalog search page limit). For compatibility with clients
        /// written against the earlier 1000 bound, the server still reduces a
        /// value from 51 to 1000 to 50 rather than rejecting it.
        @httpQuery("maxResults")
        @range(min: 1, max: 50)
        maxResults: Integer

        @httpQuery("reviewStatus")
        reviewStatus: ReviewStatus
    }

    output := with [PaginatedOutput] {
        /// Page of table summaries.
        @required
        items: TableSummaryList

        /// Number of assets skipped due to retrieval or parsing failures.
        /// Present only when one or more assets could not be loaded, indicating
        /// a degraded (partial) response.
        skippedAssets: Integer
    }
}

/// Get full table metadata including all columns with business metadata.
@http(method: "GET", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}")
@readonly
operation GetSourceTable {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the table.
        @required
        @httpLabel
        sourceId: SourceId

        /// Identifier of the table to fetch.
        @required
        @httpLabel
        @length(min: 1, max: 1024)
        tableId: String
    }

    output: GetSourceTableOutput
}

@output
structure GetSourceTableOutput {
    /// Unique table identifier (database.table format).
    @required
    tableId: String

    /// Table name.
    @required
    name: String

    /// Database the table belongs to.
    @required
    database: String

    @required
    reviewStatus: ReviewStatus

    /// Metadata for every column in the table.
    @required
    columns: ColumnMetadataList

    businessMetadata: BusinessMetadataOutput

    primaryKey: PrimaryKeyOutput

    /// Foreign-key relationships reported for the table.
    foreignKeys: ForeignKeyList

    technicalMetadata: TechnicalMetadataOutput

    /// True when a re-scan found this table removed from the source; it is
    /// deleted on approve unless the steward keeps it. Absent/false otherwise.
    pendingDeletion: Boolean

    /// Old-vs-new breakdown of what the current re-scan changed for this table,
    /// for the steward's before/after review. Present only while the source is
    /// in RESCAN_REVIEW and this table changed; absent otherwise.
    rescanDiff: RescanTableDiff

    /// True when the current re-scan discovered this table for the first time
    /// (it did not exist in the last approved scan). It therefore has no
    /// old-vs-new diff — the whole table is new. Absent/false otherwise.
    added: Boolean

    /// Human-readable warning that the table cannot be queried through the
    /// source's execution engine, even though it was discovered. Set on
    /// Athena-federated sources (Snowflake, Oracle, and other JDBC engines that
    /// serve through Athena) when the table name or a column name contains a
    /// character Athena federation cannot address. Derived at read time; not
    /// persisted. Absent when the table is fully addressable.
    queryWarning: String
}

// ── Resource-oriented review endpoints ────────────────────────────────────────
//
// Replaces the deprecated ReviewSourceMetadata "god endpoint" with six
// single-purpose operations. Bulk approve/reject is async (202) to avoid the
// API Gateway 29s timeout for sources with 75+ tables. Per-table and
// per-column review/edit are synchronous and fast (~400ms) because they
// operate on a single asset.
//
// Cascade semantics:
//   ApproveSource cascades APPROVED to all PENDING tables and PENDING columns.
//   ReviewSourceTable APPROVED cascades to PENDING columns on that table only.
//   Neither cascade overrides REJECTED status — explicit re-approval required.
//
// Idempotency:
//   All review endpoints are idempotent. Approving an already-approved
//   resource is a 200 no-op. The async bulk endpoints transition status
//   PENDING_REVIEW → APPROVING via a conditional DynamoDB update so duplicate
//   SQS messages cannot start two workers.
//
// Edit vs. review separation:
//   UpdateSourceTableMetadata / UpdateSourceColumnMetadata sets
//   enrichmentSource = STEWARD_EDITED and does NOT change reviewStatus.
//   "Edit + Approve" UX is two calls: PATCH /metadata, then PUT /review.
/// Approve all PENDING tables and columns of a DATABASE source asynchronously.
///
/// Returns 202 immediately and transitions the source's status to APPROVING.
/// A background worker writes DataZone asset revisions for any asset whose
/// review status actually changes. On completion the source's status becomes
/// APPROVED; on failure it becomes APPROVAL_FAILED. Clients poll the source's
/// status via GetSource until it leaves the APPROVING state.
///
/// Returns 409 if the source is not in PENDING_REVIEW or APPROVAL_FAILED.
///
/// Takes no clientToken: it is safe to retry as is. The request is a
/// conditional status transition, so a duplicate while the first is in flight
/// (APPROVING) or after it finished (APPROVED) gets 409 and starts no second
/// worker; after APPROVAL_FAILED a retry is the intended recovery.
@http(method: "POST", uri: "/namespaces/{namespaceId}/sources/{sourceId}/approve", code: 202)
operation ApproveSource {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to approve.
        @required
        @httpLabel
        sourceId: SourceId
    }

    output := {
        /// Identifier of the source being approved.
        @required
        sourceId: String

        @required
        status: SourceStatus
    }
}

/// Reject all PENDING tables and columns of a DATABASE source asynchronously.
///
/// Returns 202 immediately and transitions the source's status to REJECTING.
/// A background worker writes DataZone asset revisions, marking each
/// non-REJECTED column as REJECTED. On success the source becomes REJECTED,
/// which is terminal (rejecting a re-scan instead restores the pre-rescan
/// state and returns the source to APPROVED). On failure it becomes
/// REJECTION_FAILED. Clients
/// poll the source's status via GetSource until it leaves the REJECTING state.
///
/// Returns 409 if the source is not in PENDING_REVIEW or REJECTION_FAILED.
///
/// Takes no clientToken: it is safe to retry as is. The request is a
/// conditional status transition, so a duplicate while the first is in flight
/// (REJECTING) or after it finished (REJECTED, or APPROVED after a re-scan
/// reject) gets 409 and starts no second worker; after REJECTION_FAILED a retry
/// is the intended recovery.
@http(method: "POST", uri: "/namespaces/{namespaceId}/sources/{sourceId}/reject", code: 202)
operation RejectSource {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to reject.
        @required
        @httpLabel
        sourceId: SourceId
    }

    output := {
        /// Identifier of the source being rejected.
        @required
        sourceId: String

        @required
        status: SourceStatus
    }
}

/// Review a single table — set reviewStatus to APPROVED or REJECTED.
///
/// Cascades to PENDING columns on that table only (REJECTED columns are not
/// touched). DataZone asset revision is only written when the resulting
/// status differs from the existing one.
@http(method: "PUT", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review")
@idempotent
operation ReviewSourceTable {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the table.
        @required
        @httpLabel
        sourceId: SourceId

        @required
        @httpLabel
        tableId: TableId

        @required
        decision: ReviewDecision
    }

    output := {
        /// Identifier of the reviewed table.
        @required
        tableId: String

        @required
        reviewStatus: ReviewStatus
    }
}

/// Edit a single table's business metadata (description, synonyms, glossary
/// terms, tags). Sets enrichmentSource = STEWARD_EDITED.
///
/// Does NOT change reviewStatus. Use ReviewSourceTable to approve/reject.
@http(method: "PATCH", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata")
operation UpdateSourceTableMetadata {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the table.
        @required
        @httpLabel
        sourceId: SourceId

        @required
        @httpLabel
        tableId: TableId

        @required
        overrides: MetadataOverrides
    }

    output := {
        /// Identifier of the updated table.
        @required
        tableId: String

        @required
        reviewStatus: ReviewStatus
    }
}

/// Review a single column on a table — set reviewStatus to APPROVED or REJECTED.
///
/// DataZone asset revision is only written when the resulting status differs
/// from the existing one.
@http(method: "PUT", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review")
@idempotent
operation ReviewSourceColumn {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the column.
        @required
        @httpLabel
        sourceId: SourceId

        @required
        @httpLabel
        tableId: TableId

        @required
        @httpLabel
        columnName: ColumnName

        @required
        decision: ReviewDecision
    }

    output := {
        /// Identifier of the table containing the column.
        @required
        tableId: String

        /// Name of the reviewed column.
        @required
        columnName: String

        @required
        reviewStatus: ReviewStatus
    }
}

/// Decline a re-scan-flagged removal so approving the re-scan will NOT delete
/// it. Drops the table (or one column of it) from the re-scan removal set in the
/// backup blob; the surfaced pendingDeletion marker clears on the next read.
///
/// "Removed from the source" does not always mean "deleted" — a partial scan, a
/// permission change, or a narrowed include/exclude filter can drop a table or
/// column that should be kept. This lets the steward veto a specific removal.
///
/// Only valid while the source is in RESCAN_REVIEW. Omit columnName to keep the
/// whole table; set it to keep one removed column. Idempotent — keeping an item
/// that is not in the removal set is a no-op.
@http(method: "PUT", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep")
@idempotent
operation KeepRescanRemoval {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the flagged table.
        @required
        @httpLabel
        sourceId: SourceId

        @required
        @httpLabel
        tableId: TableId

        /// If set, keep only this removed column of the table. Omit to keep the
        /// whole removed table.
        columnName: ColumnName
    }

    output := {
        /// Identifier of the table the kept item belongs to.
        @required
        tableId: String

        /// The kept column, echoed back only when keeping a single column.
        columnName: String

        /// The item's removal state after the keep. Always false — the item is
        /// no longer pending deletion.
        @required
        pendingDeletion: Boolean
    }
}

/// Edit a single column's business metadata. Sets
/// enrichmentSource = STEWARD_EDITED. Does NOT change reviewStatus.
@http(
    method: "PATCH"
    uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata"
)
operation UpdateSourceColumnMetadata {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the column.
        @required
        @httpLabel
        sourceId: SourceId

        @required
        @httpLabel
        tableId: TableId

        @required
        @httpLabel
        columnName: ColumnName

        @required
        overrides: MetadataOverrides
    }

    output := {
        /// Identifier of the table containing the column.
        @required
        tableId: String

        /// Name of the updated column.
        @required
        columnName: String

        @required
        reviewStatus: ReviewStatus
    }
}

/// Edit a table's primary key and foreign key relationships. Steward intent is
/// authoritative: affected keys are stored with source = STEWARD_SPECIFIED,
/// overriding deterministic or AI-inferred keys. Provide `primaryKey` and/or
/// `foreignKeys` — an omitted field is left unchanged; an empty list clears it.
/// Key columns are validated against the table's columns. Does NOT change
/// reviewStatus.
@http(method: "PATCH", uri: "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys")
operation UpdateSourceTableKeys {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source containing the table.
        @required
        @httpLabel
        sourceId: SourceId

        @required
        @httpLabel
        tableId: TableId

        primaryKey: PrimaryKeyInput

        /// Foreign-key relationships to set for the table.
        @length(max: 1000)
        foreignKeys: ForeignKeyInputList
    }

    output := {
        /// Identifier of the updated table.
        @required
        tableId: String

        @required
        reviewStatus: ReviewStatus
    }
}

// ── Scan job (DATABASE sources) ───────────────────────────────────────────────
/// Get the status and results of a scan job for a DATABASE source.
@http(method: "GET", uri: "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}")
@readonly
operation GetSourceScanJob {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source the scan job belongs to.
        @required
        @httpLabel
        sourceId: SourceId

        /// Identifier of the scan job to fetch.
        @required
        @httpLabel
        @length(min: 1, max: 128)
        jobId: String
    }

    output: GetSourceScanJobOutput
}

@output
structure GetSourceScanJobOutput {
    /// Unique scan job identifier.
    @required
    jobId: String

    /// Identifier of the source scanned.
    @required
    sourceId: String

    @required
    status: SourceScanJobStatus

    /// Number of tables discovered by the scan.
    tablesDiscovered: Integer

    /// Tables processed so far, counting both unchanged-on-inspection and
    /// enriched. Published as the job advances, so it lags by a few seconds.
    tablesProcessed: Integer

    /// Denominator for `tablesProcessed`. Falls back to the previous scan's
    /// table count until this scan's discovery has finished enumerating.
    tablesTotal: Integer

    /// Number of tables added since the previous scan.
    tablesAdded: Integer

    /// Number of tables removed since the previous scan.
    tablesRemoved: Integer

    /// Number of tables modified since the previous scan.
    tablesModified: Integer

    /// Timestamp when the scan job started.
    @required
    startedAt: Timestamp

    /// Timestamp when the scan job completed.
    completedAt: Timestamp

    /// Error message if the scan job failed.
    errorMessage: String

    /// Number of tables the scan listed but could not read.
    ///
    /// Absent when none failed, rather than zero, so it can be used directly to
    /// filter for degraded scans. A non-zero value means the scan SUCCEEDED but
    /// is incomplete: those tables carry no columns, no comments, and no declared
    /// keys, and AI enrichment will have generated descriptions over the gap — so
    /// a reviewer must not read the result as complete. Only connectors that read
    /// each table separately can report this; one that returns a table's schema in
    /// the same call that lists it cannot partially fail.
    tablesFailed: Integer

    /// The unreadable tables as `database.table`, capped in length.
    ///
    /// A signal for diagnosis, not an inventory — `tablesFailed` is the exact
    /// figure and this list may be shorter than it.
    failedTables: FailedTableList

    /// Warnings about the source's filters, absent when none. Set when a filter
    /// that looks like a regular expression matched nothing — filters are globs,
    /// so the scan succeeded without the intended filtering.
    filterWarnings: FilterWarningList
}

/// Plain-language warnings about a source's schema/table filters.
list FilterWarningList {
    member: String
}

/// Qualified `database.table` names of tables a scan listed but could not read.
list FailedTableList {
    member: String
}

// ── Scan history (DATABASE sources) ───────────────────────────────────────────
/// List the scan and review history for a DATABASE source, newest first.
/// Combines discovery/enrichment scan rows with steward approve/reject events
/// so the console can show a real audit trail instead of a derived guess.
///
/// Paginated: a request without `nextToken` returns the newest page; follow
/// `nextToken` until it is absent to read the whole history.
@http(method: "GET", uri: "/namespaces/{namespaceId}/sources/{sourceId}/scan")
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "items")
operation ListSourceScanJobs {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source whose history to list.
        @required
        @httpLabel
        sourceId: SourceId

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of entries to return per page. Defaults to 1000, so a
        /// caller that does not follow `nextToken` still sees the whole history
        /// of all but the busiest sources.
        @httpQuery("maxResults")
        @range(min: 1, max: 1000)
        maxResults: Integer
    }

    output: ListSourceScanJobsOutput
}

@output
structure ListSourceScanJobsOutput with [PaginatedOutput] {
    /// History entries, newest first.
    @required
    items: ScanJobEntryList
}

/// Configure (or disable) the recurring rescan schedule for a DATABASE source.
/// Setting enabled=true with a scheduleExpression creates or updates an
/// EventBridge schedule that fires a SCHEDULED rescan on that cadence; setting
/// enabled=false removes it. A source in DELETING or DELETE_FAILED returns
/// ConflictError (409); deleting a source removes its schedule.
@http(method: "PUT", uri: "/namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule")
@idempotent
operation PutSourceRescanSchedule {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to schedule rescans for.
        @required
        @httpLabel
        sourceId: SourceId

        /// Whether the recurring rescan should be active.
        @required
        enabled: Boolean

        /// EventBridge schedule expression (e.g. "rate(1 day)" or
        /// "cron(0 3 * * ? *)"). Required when enabled=true.
        ///
        /// The cadence is floored, because every tick is a full discovery plus
        /// enrichment pass. A `rate()` below the floor is rejected with 400, a
        /// `cron()` must name a single minute so it cannot fire sub-hourly, and
        /// one-time `at()` expressions are not accepted.
        @length(max: 256)
        scheduleExpression: String

        /// IANA timezone for cron evaluation. Defaults to UTC.
        @length(max: 256)
        timezone: String
    }

    output := {
        /// Identifier of the source.
        @required
        sourceId: String

        /// The resulting schedule configuration.
        @required
        rescanSchedule: RescanSchedule
    }

    errors: [
        ConflictError
    ]
}

/// A single scan-history entry: either a scan of the source or a steward
/// review decision.
list ScanJobEntryList {
    member: ScanJobEntry
}

/// Enable or disable event-driven rescans for a DATABASE source (Glue only).
/// When enabled, an EventBridge rule matching the source's Glue Data Catalog
/// changes fires an EVENT rescan; disabling removes the rule. A source in
/// DELETING or DELETE_FAILED returns ConflictError (409); deleting a source
/// removes its rule.
@http(method: "PUT", uri: "/namespaces/{namespaceId}/sources/{sourceId}/event-rescan")
@idempotent
operation PutSourceEventRescan {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the source to configure.
        @required
        @httpLabel
        sourceId: SourceId

        /// Whether event-driven rescans should be active.
        @required
        enabled: Boolean
    }

    output := {
        /// Identifier of the source.
        @required
        sourceId: String

        /// The resulting event-driven rescan configuration.
        @required
        eventRescan: EventRescanConfig
    }

    errors: [
        ConflictError
    ]
}

/// One row in a source's scan history.
structure ScanJobEntry {
    /// When the entry occurred (scan start, or the moment the review resolved).
    @required
    at: Timestamp

    /// Whether this row is a scan or a review event. Absent on legacy scan-job
    /// rows written before review events existed — treat a missing value as SCAN.
    eventType: ScanJobEventType

    /// Status of the row. For a SCAN this is the scan-job status
    /// (IN_PROGRESS/DISCOVERING/ENRICHING/COMPLETED/FAILED/CANCELLED); for a
    /// REVIEW it is the terminal source status the decision produced
    /// (e.g. APPROVED, REJECTED, APPROVAL_FAILED). Free-form because the two
    /// event kinds draw from different status vocabularies.
    status: String

    /// For a SCAN row: whether it was a full or incremental (re-scan) run.
    scanType: String

    /// What triggered a SCAN row: the first scan on connect, a user-initiated
    /// re-scan, or an automated one from a schedule or a matched event. Absent
    /// on rows written before triggers were recorded.
    triggerType: ScanTrigger

    /// Number of tables discovered by the scan (SCAN rows).
    tablesDiscovered: Integer

    /// Number of tables approved as of this review (REVIEW rows).
    tablesApproved: Integer

    /// Timestamp when the scan job completed (SCAN rows).
    completedAt: Timestamp

    /// Error message if the scan job failed (SCAN rows).
    errorMessage: String

    /// The steward's decision for a REVIEW row.
    decision: ReviewDecision

    /// True when this event resolved a re-scan review (rather than an initial
    /// approve/reject). REVIEW rows only.
    isRescan: Boolean
}

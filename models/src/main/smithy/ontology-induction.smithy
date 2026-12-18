// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Ontology induction — shapes for automated ontology generation from data sources.
// The service definition lives in control-plane.smithy (ControlPlaneService).
// Induction operations are control plane: they orchestrate ontology generation
// from structured data source metadata (schema, constraints, relationships).
$version: "2"

namespace com.amazon.semanticcontext.ontologyinduction

use com.amazon.semanticcontext.common#ClientToken
use com.amazon.semanticcontext.common#ConflictError
use com.amazon.semanticcontext.common#NotFoundError
use com.amazon.semanticcontext.common#OntologyId
use com.amazon.semanticcontext.common#PaginatedOutput
use com.amazon.semanticcontext.common#PaginationToken
use com.amazon.semanticcontext.common#PresignedUrl
use com.amazon.semanticcontext.common#ServiceUnavailableError
use com.amazon.semanticcontext.common#Uuid
use com.amazon.semanticcontext.common#ValidationError
use com.amazon.semanticcontext.graphstudio#StudioConflictError
use com.amazon.semanticcontext.graphstudio#StudioRevision
use com.amazon.semanticcontext.metric#DataSourceId
use com.amazon.semanticcontext.ontologygraph#OntologyDeploymentStatus

// ── Local constrained primitives ────────────────────────────────────
/// Ontology URI prefix (IRI base for generated classes/properties).
/// Keep in sync with ONTOLOGY_URI_PREFIX_RE in libs/common/src/coa_common/constants.py.
@length(min: 10, max: 2048)
@pattern("^https?://[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}))?(?:/(?!\\.\\.?(?:[/#]|$))(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+)*/?#?$")
string OntologyUriPrefix

/// Induction strategy name.
enum InductionStrategy {
    /// Structured strategy: induce an ontology directly from relational table schemas.
    TABLE_TO_ONTOLOGY = "table_to_ontology"

    /// The RIGOR ontology induction strategy. Available only for namespaces
    /// whose language has the primary subtag `en`; any other namespace is
    /// rejected with a validation error before a job starts.
    RIGOR_ONTOLOGY = "rigor_ontology"

    /// Unstructured strategy: induce an ontology from a lexical knowledge graph.
    UNSTRUCTURED_LEXICAL_GRAPH = "unstructured_lexical_graph"

    /// Document-to-table bridge, run on its own on the namespace's already
    /// accepted ontology named by `ontologyUriPrefix`. Links document-induced
    /// classes to table and column classes and proposes document-derived
    /// definitions for those tables and columns. Needs an accepted table
    /// ontology with R2RML mappings into which a document induction was also
    /// accepted (the same ontology). Writes nothing itself: the completed job
    /// names a pending proposal (`bridgeReport.proposalId`) holding the touched
    /// tables with their new definitions, which is reviewed and accepted like
    /// any other proposal. `datasourceIds` is ignored; send an empty list.
    /// Returns a `jobId` to poll with GetInductionJob.
    BRIDGE_TO_TABLES = "bridge_to_tables"
}

/// Grounding mode — how aggressively induced classes are aligned to existing
/// ontologies. NONE disables grounding; STANDARD auto-grounds exact-name
/// matches; ENHANCED (default) always defers to the LLM reranker for
/// domain verification.
enum GroundingMode {
    /// Grounding disabled — induced classes are never aligned to existing ontologies.
    NONE = "NONE"

    /// Auto-grounds exact-name matches against existing ontologies.
    STANDARD = "STANDARD"

    /// Default — always defers to the LLM reranker for domain verification.
    ENHANCED = "ENHANCED"
}

/// Induction job status.
///
/// The first group of stages (PENDING through FAILED) covers the structured
/// induction pipeline (induce_catalog). The second group covers the
/// unstructured induction pipeline stage progression
/// (querying_neptune → sampling → generating_descriptions → resolving_iris →
/// applying_rules → entailment → serializing → storing → completed | failed).
enum InductionJobStatus {
    /// The job is queued and has not started.
    PENDING = "pending"

    /// Fetching data source metadata (schema, constraints, relationships).
    FETCHING_METADATA = "fetching_metadata"

    /// Loading the existing ontologies to ground against.
    LOADING_GROUNDING_ONTOLOGIES = "loading_grounding_ontologies"

    /// Generating embeddings for matching.
    GENERATING_EMBEDDINGS = "generating_embeddings"

    /// Matching induced concepts against grounding ontologies.
    MATCHING = "matching"

    /// Building the induced ontology.
    BUILDING_ONTOLOGY = "building_ontology"

    /// Persisting the induced ontology and proposal.
    STORING = "storing"

    /// The induction job finished successfully.
    COMPLETED = "completed"

    /// The induction job failed.
    FAILED = "failed"

    // ── Unstructured induction stages ────────────────────────────────
    /// Unstructured stage: querying the Neptune knowledge graph.
    QUERYING_NEPTUNE = "querying_neptune"

    /// Unstructured stage: sampling graph data.
    SAMPLING = "sampling"

    /// Unstructured stage: generating concept descriptions.
    GENERATING_DESCRIPTIONS = "generating_descriptions"

    /// Unstructured stage: resolving concept IRIs.
    RESOLVING_IRIS = "resolving_iris"

    /// Unstructured stage: applying induction rules.
    APPLYING_RULES = "applying_rules"

    /// Unstructured stage: running entailment/reasoning.
    ENTAILMENT = "entailment"

    /// Unstructured stage: serializing the induced ontology.
    SERIALIZING = "serializing"

    // ── Document-to-table bridge ─────────────────────────────────────
    /// Bridge job (`bridge_to_tables` strategy) in progress. The current step
    /// is in the job's `progress` field. A bridge job goes
    /// pending → running → completed | failed.
    RUNNING = "running"
}

/// Opt-in expansion for `GetInductionJob`. Omitting it returns the slim poll
/// shape: every scalar count, `status`, `proposalId`/`duplicateOf` and `error`
/// are preserved, but `report.matches` is returned empty so the response stays
/// under the API's 6MB response cap (at 50k tables the full match list holds
/// ~836k entries and makes a completed job unpollable). Per-match detail is
/// persisted on the proposal and read via the proposal endpoints.
enum IncludeMode {
    /// Return the full induction report including every entry in `report.matches`.
    /// May exceed the 6MB response cap on large inductions — intended for
    /// debugging, not for polling.
    REPORT = "report"

    /// Synonym for `report`.
    FULL = "full"
}

/// Discriminator distinguishing structured (table-to-ontology) induction runs
/// from unstructured (knowledge-graph-to-ontology) induction runs. Persisted
/// as a top-level attribute on `OntologyProposals` and induction-job items
/// so the steward review queue and list endpoints can filter by origin.
enum InductionSourceType {
    /// A structured (table-to-ontology) induction run.
    STRUCTURED = "STRUCTURED"

    /// An unstructured (knowledge-graph-to-ontology) induction run.
    UNSTRUCTURED = "UNSTRUCTURED"

    /// A document-to-table bridge run (`bridge_to_tables` strategy) over an
    /// accepted ontology. Its result is a pending proposal (or none on a dry
    /// run); `bridgeReport.proposalId` names it.
    BRIDGE = "BRIDGE"
}

/// Proposal status.
///
/// ``inducing`` is the FIRST in-flight state: the induction was triggered and
/// a background worker is building the ontology. A stub proposal row is written
/// at trigger time (so the run is visible in the proposals list immediately and
/// survives a browser refresh); the same row is upserted to ``pending`` when the
/// worker finishes, or to ``failed`` if it errors. Clients poll ``ListProposals``
/// to observe the transition.
///
/// ``accepting`` is a later in-flight state: the user submitted ``AcceptProposal``
/// and a background worker is publishing the proposal as the namespace's next
/// immutable ontology version, merged onto the newest version (a proposal open in
/// the Ontology designer is published as its draft, which becomes the whole next
/// version). Publishing changes nothing that is served. The status then flips to
/// ``accepted`` with ``publishedVersion``, or to ``accept_failed`` with
/// ``acceptError`` giving the reason. A deployment of the published version starts
/// right after the accept unless ``deploy`` was false (``autoDeployId`` with its
/// ``autoDeployStatus``, or ``autoDeployHeld`` when it could not start), and
/// ``DeployOntologyVersion`` deploys the version otherwise. A failed publish leaves
/// serving untouched, so an ``accept_failed`` proposal is re-acceptable: the client
/// may submit ``AcceptProposal`` again once the cause is resolved. Clients poll
/// ``GetProposal`` to observe the transitions.
///
/// ``embeddings_sync`` is no longer entered. The accept pipeline before ontology
/// versions set it while the embeddings it had written became searchable; a
/// proposal still in it counts as an accept in progress.
enum ProposalStatus {
    /// First in-flight state: induction triggered, a worker is building the ontology.
    INDUCING = "inducing"

    /// The ontology finished building and the proposal awaits review.
    PENDING = "pending"

    /// In-flight state: a worker is publishing the accepted proposal as the namespace's next ontology version.
    ACCEPTING = "accepting"

    /// In-flight state of the accept pipeline before ontology versions, no longer entered: it waited
    /// for the embeddings that accept wrote to become searchable. A proposal still in it counts as an
    /// accept in progress.
    EMBEDDINGS_SYNC = "embeddings_sync"

    /// The accept published the proposal as version ``publishedVersion``; deploying that version is a
    /// separate step (see ``autoDeployStatus``).
    ACCEPTED = "accepted"

    /// An accept ran but its publish failed; ``acceptError`` gives the reason. Terminal for that
    /// attempt, but the proposal stays re-acceptable: a failed publish leaves serving untouched, so
    /// re-submitting ``AcceptProposal`` after fixing the cause publishes again.
    ACCEPT_FAILED = "accept_failed"

    /// The proposal was rejected by a reviewer.
    REJECTED = "rejected"

    /// The proposal was cancelled.
    CANCELLED = "cancelled"

    /// The proposal's Turtle/R2RML content was revised by the user.
    UPDATED = "updated"

    /// Induction or acceptance failed.
    FAILED = "failed"
}

/// Concept match type.
enum MatchType {
    /// An exact match to an existing concept.
    EXACT = "exact"

    /// A high-confidence match to an existing concept.
    HIGH_CONFIDENCE = "high_confidence"

    /// An ambiguous match requiring review.
    AMBIGUOUS = "ambiguous"

    /// No match found — a novel concept was created.
    NOVEL = "novel"
}

/// Confidence threshold for matching (0.0 to 1.0).
@range(min: 0, max: 1)
float ConfidenceThreshold

/// Output-token cap for the ENHANCED-mode LLM grounding rerank.
/// The upper bound mirrors the induction pipeline's top-end output-token
/// budget; it is a schema guardrail against typos/absurd values, not an
/// Amazon Bedrock API limit. Omitted → the server default (1000) is used.
@range(min: 1, max: 8192)
integer RerankMaxTokens

/// Switches for one document-to-table bridge run. Every member is optional;
/// an omitted member takes the default named in its description. An unknown
/// member is rejected. The run makes one LLM call per batch of up to 25
/// columns of each table that has document evidence, plus grounding and
/// embedding calls; `maxTables` caps that one-off cost.
structure BridgeOptions {
    /// Most table classes considered in one run. Default 60.
    @range(min: 1, max: 200)
    maxTables: Integer

    /// Tables processed in parallel. Default 6.
    @range(min: 1, max: 16)
    concurrency: Integer

    /// Compute and report the plan without creating a proposal. Default false.
    dryRun: Boolean
}

/// Outcome of a document-to-table bridge run, on a completed bridge job.
/// Name lists are capped; counts are not. Additional diagnostic counters
/// may appear.
structure BridgeReport {
    /// Ontology the bridge ran on.
    ontologyId: String

    /// Whether this was a dry run (no proposal created).
    dryRun: Boolean

    /// The pending proposal holding the planned changes (absent on a dry run
    /// or when nothing would change). Accept it to write them.
    proposalId: String

    /// Table classes considered.
    tablesConsidered: Integer

    /// Tables that had any document evidence and were sent to the LLM.
    tablesWithEvidence: Integer

    /// Tables with no document evidence (left unchanged).
    tablesWithoutEvidence: StringList

    /// Definitions proposed for tables.
    tableDefinitions: Integer

    /// Definitions proposed for columns.
    columnDefinitions: Integer

    /// Definitions that replaced a placeholder description (the old text is
    /// kept in the description history).
    replacedBoilerplate: Integer

    /// Replacements decided by the word-based placeholder check.
    replacedByRule: Integer

    /// Replacements decided only by the model judging the existing description
    /// a placeholder: the ones to review before accepting.
    replacedByModel: Integer

    /// Tables and columns whose description the model alone judged a
    /// placeholder (capped).
    replacedByModelSubjects: StringList

    /// Definitions appended after an informative existing description.
    appendedToExisting: Integer

    /// `skos:closeMatch` / `skos:relatedMatch` links from tables to document classes.
    tableLinks: Integer

    /// `skos:closeMatch` / `skos:relatedMatch` links from columns to document classes.
    columnLinks: Integer

    /// Names of the tables given a definition (capped).
    definedTables: StringList

    /// Names of the columns given a definition (capped).
    definedColumns: StringList

    /// The links proposed, one per entry as "<table or table.column>
    /// <closeMatch|relatedMatch> <document class label>" (capped).
    links: StringList

    /// Definition LLM calls made.
    llmCalls: Integer

    /// Definition LLM calls that failed after retries.
    llmFailures: Integer

    /// First LLM error seen, if any.
    firstLlmError: String

    /// Tables whose definition calls all failed.
    failedTables: StringList

    /// Run notes (missing evidence sources, search failures).
    notes: StringList

    /// Wall-clock run time in seconds.
    elapsedSeconds: Integer
}

// ── Operations ──────────────────────────────────────────────────────
/// Start an ontology induction job from one or more data sources.
/// Returns immediately with a job ID; induction runs asynchronously.
@http(method: "POST", uri: "/namespaces/{namespaceId}/induce", code: 202)
operation StartInduction {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Data source IDs to induct from. The table-based strategies
        /// (`table_to_ontology`, `rigor_ontology`) need at least one; an empty
        /// list is rejected with a 400. `unstructured_lexical_graph` reads the
        /// lexical graph instead and accepts an empty list. `bridge_to_tables`
        /// runs on an accepted ontology and ignores the list; send an empty one.
        @required
        @length(max: 1000)
        datasourceIds: DataSourceIdList

        /// URI prefix for generated ontology classes and properties. For the
        /// `bridge_to_tables` strategy, the ID of the accepted ontology to
        /// bridge (404 if the namespace has no such ontology).
        @required
        ontologyUriPrefix: OntologyUriPrefix

        /// Human-readable label for this induction run.
        @length(max: 256)
        label: String

        /// Confidence threshold for matching against existing ontologies.
        confidenceThreshold: ConfidenceThreshold

        /// Output-token cap for the ENHANCED-mode LLM grounding rerank.
        /// Raise it when a reasoning model truncates its JSON answer (the
        /// rerank fails loud naming this knob). Omitted → server default (1000).
        rerankMaxTokens: RerankMaxTokens

        /// Induction strategy to use.
        strategy: InductionStrategy

        /// Options for the `bridge_to_tables` strategy. Omitted → every
        /// option takes its default. Set on another strategy it returns 400.
        bridgeOptions: BridgeOptions

        /// Existing ontology IDs to ground against (reuse existing concepts).
        groundingOntologyIds: GroundingOntologyIdList

        /// How aggressively to ground induced classes against existing ontologies.
        /// Defaults to ENHANCED when omitted.
        groundingMode: GroundingMode

        /// Caller-selected lexical sources are not supported. A Neptune Analytics
        /// graph ARN or graph id returns HTTP 422 with ``detail.code`` set to
        /// ``UNSUPPORTED_SOURCE``; the ``neptune-db`` sentinel names the
        /// deployment-configured lexical source, the same as omitting the field.
        @deprecated(message: "Caller-selected lexical sources are not supported; omit this field.", since: "2026-10-01")
        @length(min: 1, max: 2048)
        @pattern("^(?:neptune-db|g-[a-z0-9]+|arn:aws[a-z-]*:neptune-graph:[a-z0-9-]+:[0-9]{12}:graph/g-[a-z0-9]+)$")
        graphArn: String

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original result instead of creating
        /// a duplicate; reusing the token with different parameters is rejected with
        /// ConflictError (409).
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Unique job identifier for tracking progress.
        @required
        jobId: Uuid
    }

    errors: [
        ValidationError
        NotFoundError
        ConflictError
    ]
}

/// Get the status and results of an induction job.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/induce/jobs/{jobId}", code: 200)
operation GetInductionJob {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        jobId: Uuid

        /// Omitted (default) returns a slim poll shape with `report.matches`
        /// emptied so the response stays under the API-proxy Lambda's 6MB
        /// response cap at scale (avoids 413 RequestEntityTooLarge). `report`
        /// or `full` returns the full report including every concept match,
        /// which may exceed that cap on large inductions. See #807.
        @httpQuery("include")
        include: IncludeMode
    }

    output := {
        @required
        jobId: Uuid

        @required
        status: InductionJobStatus

        /// Timestamp when the induction job was created.
        @required
        createdAt: Timestamp

        /// Induction report (populated when status is COMPLETED).
        report: InductionReport

        /// Origin of this run; `BRIDGE` for a `bridge_to_tables` job. Items
        /// lacking it are STRUCTURED.
        sourceType: InductionSourceType

        /// Current step of a running bridge job, as short free text
        /// (e.g. "writing definitions for 12 tables").
        progress: String

        /// Bridge outcome (populated when a `bridge_to_tables` job is COMPLETED).
        bridgeReport: BridgeReport

        /// Error message (populated when status is FAILED).
        error: String
    }

    errors: [
        NotFoundError
    ]
}

/// List induction jobs for a namespace, one page at a time.
///
/// A page can hold fewer than `maxResults` jobs, or none, while `nextToken` is
/// present: each request reads a bounded slice of the job table. Keep paging
/// until `nextToken` is absent. Jobs are newest-first within a page only.
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "jobs")
@http(method: "GET", uri: "/namespaces/{namespaceId}/induce/jobs", code: 200)
operation ListInductionJobs {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Filter by job status. Also accepts `ingested` (the job's proposal
        /// was accepted) and `cancelled`, which the service stores but this
        /// enum does not list. Any other value returns 400 listing the allowed
        /// values.
        @httpQuery("status")
        status: InductionJobStatus

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of jobs to return in one page (default 50).
        @httpQuery("maxResults")
        @range(min: 1, max: 200)
        maxResults: Integer
    }

    output := with [PaginatedOutput] {
        /// Induction jobs matching the query.
        @required
        jobs: InductionJobSummaryList
    }
}

/// List data sources that have been successfully inducted, one page at a time,
/// ordered by data source ID.
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "datasources")
@http(method: "GET", uri: "/namespaces/{namespaceId}/induce/datasources/induced", code: 200)
operation ListInducedDatasources {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of data sources to return in one page (default 1000).
        @httpQuery("maxResults")
        @range(min: 1, max: 1000)
        maxResults: Integer
    }

    output := with [PaginatedOutput] {
        /// Data sources that have been successfully inducted.
        @required
        datasources: InducedDatasourceList
    }
}

/// List ontology proposals for a namespace, newest first, one page at a time.
///
/// Proposals are ordered by creation time, newest first, so the first page
/// holds the newest `maxResults` matches and later pages continue with older
/// ones. Keep paging until `nextToken` is absent.
///
/// A proposal's ``auto_deploy_held`` lists the governed metrics that held its
/// auto-deploy as ``GetProposal``'s ``autoDeployHeld`` does: for a caller whose
/// grant declares `allowedMetrics` the list is empty and ``metricsHidden`` is true.
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "proposals")
@http(method: "GET", uri: "/namespaces/{namespaceId}/proposals", code: 200)
operation ListProposals {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Filter by proposal status.
        @httpQuery("status")
        status: ProposalStatus

        /// Filter by target ontology ID. The server also accepts the legacy
        /// spelling `ontology_id`; this one wins when both are sent.
        @httpQuery("ontologyId")
        ontologyId: OntologyId

        /// Filter by induction origin. `STRUCTURED` also matches proposals
        /// recorded before the attribute existed.
        @httpQuery("source_type")
        sourceType: InductionSourceType

        /// Filter by proposal type (e.g. `induction`), exact match.
        @httpQuery("type")
        @length(min: 1, max: 64)
        proposalType: String

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of proposals to return in one page (default 50). The
        /// server also accepts the legacy spelling `limit`; this one wins.
        @httpQuery("maxResults")
        @range(min: 1, max: 200)
        maxResults: Integer
    }

    output := with [PaginatedOutput] {
        /// Proposals matching the query.
        @required
        proposals: ProposalSummaryList
    }
}

/// Get a specific proposal with full ontology content.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/proposals/{proposalId}", code: 200)
operation GetProposal {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid
    }

    output := {
        @required
        proposalId: Uuid

        @required
        status: ProposalStatus

        /// Ontology ID this proposal targets.
        @required
        ontologyId: String

        /// OWL ontology in Turtle format. Omitted for large proposals that are
        /// served out-of-band via `ontologyUrl` (a presigned S3 GET URL).
        ontologyTurtle: String

        /// R2RML mappings in Turtle format. Omitted when served via `r2rmlUrl`.
        r2rmlTurtle: String

        /// Presigned S3 GET URL for the OWL ontology Turtle when it is served
        /// out-of-band (proposals exceeding the API payload cap). Null when
        /// `ontologyTurtle` is inlined.
        ontologyUrl: PresignedUrl

        /// Presigned S3 GET URL for the R2RML Turtle when served out-of-band.
        r2rmlUrl: PresignedUrl

        /// Presigned S3 GET URL for the grounding-match list (`matches.json`)
        /// when it is served out-of-band. Null when the match list is small
        /// enough to be returned inline.
        matchesUrl: PresignedUrl

        /// Presigned S3 GET URL for the SHACL constraint config
        /// (`constraints.ttl`) when it is served out-of-band. Null when no
        /// constraints artifact exists, in which case any small inline
        /// `constraintConfig` in `metadata` is returned instead.
        constraintsUrl: PresignedUrl

        /// Proposal metadata (tables processed, classes created, etc.).
        metadata: ProposalMetadata

        /// Error message from the most recent failed accept attempt.
        /// Populated when an ``accepting`` → ``pending`` rollback occurred;
        /// cleared on the next ``AcceptProposal`` call.
        acceptError: String

        /// Version this proposal's accept published; absent until the accept succeeds.
        publishedVersion: Integer

        /// Why the automatic deployment after accept did not start (`reason`, optional `metrics`,
        /// `metricsHidden` or `error`); absent when it started or was not requested.
        autoDeployHeld: Document

        /// Identifier of the deployment started automatically after accept; absent when none was started.
        autoDeployId: String

        /// Status of the deployment `autoDeployId` names, read from that deployment on each call. It
        /// becomes `DEPLOYED` once the knowledge graph, the search embeddings and `ListOntologies` have
        /// the published version and the VKG reload has been requested; the VKG loads the version's
        /// mappings a few minutes later, or not at all when the reload fails. It stays `DEPLOYED` after a
        /// later deployment or rollback replaces the version.
        /// Absent when no deployment was started automatically or its deployment record no longer exists.
        autoDeployStatus: OntologyDeploymentStatus

        /// Progress of the latest accept (`step`, `state`, and `code` for a failure that has one, such as
        /// `RebaseRequired`); absent until an accept runs.
        acceptProgress: Document

        /// Ontology designer draft state (`base_version`, `revision`, `ontology_id`, `style`, `applied`, `redo`,
        /// `counts`, `opened_at`, `opened_by`, `updated_at`, `updated_by`); absent until the proposal is
        /// opened in the Ontology designer, after which its Turtle edits go through the designer only.
        studio: Document
    }

    errors: [
        NotFoundError
    ]
}

/// Accept a proposal asynchronously: publish it as the namespace's next immutable ontology
/// version, and deploy that version unless `deploy` is false. Returns 202 with the proposal
/// flipped to ``accepting``. Clients poll ``GetProposal`` until ``status`` becomes ``accepted``
/// (with ``publishedVersion``) or ``accept_failed`` (``acceptError`` carries the reason).
/// ``accepted`` means published, not served. With `deploy` true, ``autoDeployStatus`` gives the
/// status of the deployment the accept started. It becomes ``DEPLOYED`` once the knowledge graph,
/// the search embeddings and ``ListOntologies`` have the version; the VKG loads the version's
/// mappings a few minutes later, or not at all when its reload fails. It stays ``DEPLOYED`` after a
/// later deployment or rollback replaces the version.
/// ``autoDeployHeld`` says why no deployment started. For ``BREAKING_METRICS`` it lists the ``metrics``; for a caller
/// whose grant declares `allowedMetrics` the list is empty and ``metricsHidden`` is true, with no count.
///
/// Naturally idempotent, so there is no `clientToken`: accepting an
/// already-accepted proposal returns ``accepted`` without publishing again,
/// and a repeat while the first accept is in progress is a ConflictError (409).
///
/// An accept checks the R2RML it would publish: the proposal's or, for a proposal open in the Ontology
/// designer, its draft's. R2RML that declares an `rr:sqlQuery` view (stored before views were refused)
/// is refused with 422, `{"detail": "<message>"}`, before anything is published. R2RML with an
/// `rr:tableName` that is not a SQL identifier path is not published either: the proposal reads
/// ``accept_failed``, with an ``acceptError`` that names the literal. A map of the version the
/// proposal merges onto that reads a view or names such a table (a version published before these
/// checks) is left out of the new version, and the rest is published. Nor is a new version published
/// whose mapping reads a table or column that the approved source catalog does not have (removed by
/// a re-scan, or not approved): the proposal reads ``accept_failed``, with an ``acceptError`` that
/// names them.
///
/// A proposal open in the Ontology designer is accepted as its draft: the revision named by `expectedRevision`
/// is published, in replace mode, as the whole next version. Errors carry `detail.code`: 422
/// `ExpectedRevisionRequired` without `expectedRevision`; 409 `DraftConflict` (with the current
/// `revision`) when the draft moved on; 409 `ProposalNotEditable` (with `status`) when another accept,
/// a reject or a cancel changed the proposal's status while this request ran: this accept did not
/// run, and when `status` is `accepting`, ``GetProposal`` shows the other accept's result once it ends;
/// 409 `RebaseRequired` (with `baseVersion` and `headVersion`) when a newer version was published
/// after the draft was built. When a newer version lands after those checks the publish fails
/// instead: ``accept_failed``, with an ``acceptError`` that advises a rebase and `acceptProgress.code`
/// set to `RebaseRequired` on the proposal row.
///
/// Those three 409s are a `StudioConflictError`, `{"detail": {"code", "message", ...}}`. The other 409s
/// are a `ConflictError`, which the engine sends as `{"detail": "<message>"}`.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/accept", code: 202)
operation AcceptProposal {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        /// Target ontology ID to merge into. If omitted, uses the proposal's own ontology ID. While the
        /// namespace publishes versions of an ontology, an ID other than that ontology's is refused with 409.
        /// A target that is a foundational, uploaded or user-created ontology, or the governed metrics
        /// graph, is refused with 409 too: deploying the version would replace it.
        ontologyId: OntologyId

        /// Deploy the published version immediately (default true). When false the version is only published.
        deploy: Boolean

        /// Required for a proposal open in the Ontology designer: the draft revision the user reviewed. The accept
        /// publishes that revision as the whole next version; 409 `DraftConflict` when the draft moved on,
        /// 409 `ProposalNotEditable` when another accept changed the proposal first, 409 `RebaseRequired`
        /// when a newer version was published after it was built.
        expectedRevision: StudioRevision
    }

    output := {
        @required
        proposalId: Uuid

        @required
        status: ProposalStatus
    }

    // The structured 409 goes last: the OpenAPI keeps only the last error listed for a status code.
    errors: [
        NotFoundError
        ConflictError
        StudioConflictError
        ValidationError
    ]
}

/// Reject one or more proposals.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/reject", code: 200)
operation RejectProposals {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// IDs of the proposals to reject.
        @required
        @length(max: 1000)
        proposalIds: ProposalIdList

        /// Reason for rejecting the proposals.
        @required
        @length(max: 4096)
        reason: String
    }

    output := {
        /// Number of proposals rejected.
        @required
        rejected: Integer
    }

    errors: [
        ValidationError
    ]
}

/// Cancel a pending proposal.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/cancel", code: 200)
operation CancelProposal {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid
    }

    output := {
        @required
        proposalId: Uuid

        @required
        status: ProposalStatus
    }

    errors: [
        NotFoundError
        ConflictError
    ]
}

/// Update a proposal's Turtle/R2RML content (user revision).
///
/// Uses ``POST /update`` with proposalId in the body rather than
/// ``PATCH /{proposalId}`` because PATCH ergonomics are awkward with
/// API Gateway request validation here. Either Turtle artifact may be
/// independently revised.
///
/// A proposal open in the Ontology designer refuses the update with 409 `StudioDraftOpen`: edit it in the designer.
/// Only a proposal in review (`pending`, `updated` or `accept_failed`) is updated; any other status is a 409.
/// Both refusals also hold when the proposal is opened in the designer, or leaves review, while the update runs.
/// `StudioDraftOpen` is a `StudioConflictError`, `{"detail": {"code", "message"}}`. The other 409s are a
/// `ConflictError`, which the engine sends as `{"detail": "<message>"}`.
///
/// Revised R2RML, inline or uploaded, that declares an `rr:sqlQuery` view or an `rr:tableName` that is not
/// a SQL identifier path (a bare or double-quoted identifier, optionally schema-qualified with `.`) is
/// refused with 422, `{"detail": "<message>"}`, and nothing is saved. For table names the message lists
/// the rejected ones.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/update", code: 200)
operation UpdateProposal {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        proposalId: Uuid

        /// Revised OWL ontology in Turtle format.
        ontologyTurtle: TurtleDocument

        /// Revised R2RML mappings in Turtle format.
        r2rmlTurtle: TurtleDocument

        /// Class-level grounding choices keyed by the match's
        /// sourceTableIdentity, or by its bare sourceTable when that name is
        /// unique in the proposal. A bare sourceTable that several class-level
        /// matches share is rejected with ConflictError and nothing is saved.
        /// Values must be one of the candidates returned with the proposal.
        /// Grounding choices cannot be combined with Turtle/R2RML edits in the
        /// same request.
        @length(max: 1000)
        groundingOverrides: GroundingOverrideMap

        /// Source tables whose grounding should be cleared so they remain
        /// novel, keyed like groundingOverrides. Kept separate from
        /// groundingOverrides because OpenAPI map values cannot faithfully
        /// preserve Smithy sparse-map nulls.
        @length(max: 1000)
        novelTables: GroundingNovelTableList

        /// Set true when the revised OWL ontology was uploaded directly to S3
        /// via a presigned PUT (see GetProposalUploadUrls) instead of being sent
        /// inline in `ontologyTurtle` — for large proposals exceeding the API
        /// payload cap. Defaults to false (inline).
        ontologyUploaded: Boolean

        /// Set true when the revised R2RML was uploaded via presigned PUT
        /// instead of inline `r2rmlTurtle`. Defaults to false (inline).
        r2rmlUploaded: Boolean

        /// Immutable revision returned by GetProposalUploadUrls. Required when
        /// either uploaded flag is true so an upload cannot overwrite the
        /// proposal's currently active artifacts before validation succeeds.
        uploadRevisionId: Uuid

        /// Reviewed ConstraintConfig to persist on the proposal (steward edits to
        /// the constraint/rule review list). Stored on the proposal artifact and
        /// compiled to the published SHACL artifacts on ACCEPT — this is the
        /// Steward-review-only gate: persisting here does NOT enforce anything.
        @tags(["bounded-at-runtime"])
        constraint_config: Document

        /// Steward-authored SHACL-AF rules Turtle (`sh:sparql` and/or `sh:rule`)
        /// persisted alongside `constraint_config` and appended to the published
        /// rules artifact on ACCEPT. Parse-validated on preview.
        ///
        /// TARGETS `rules_shacl.ttl`. Independent of `custom_turtle` below —
        /// the two pastes are stored as sibling keys and compiled to SEPARATE
        /// published artifacts; neither leaks into the other.
        custom_rules_turtle: TurtleDocument

        /// Steward-authored SHACL *constraint* shapes Turtle (`sh:property` /
        /// `sh:datatype` / `sh:minCount` …) persisted alongside
        /// `constraint_config` and appended to the published CONSTRAINTS
        /// artifact on ACCEPT. Parse-validated before append, so a malformed
        /// paste is rejected at authoring time rather than breaking shape
        /// loading at query time.
        ///
        /// TARGETS `constraints_shacl.ttl` — the sibling of
        /// `custom_rules_turtle`. Use this box for value constraints and that
        /// one for inference rules / SPARQL-based checks.
        custom_turtle: TurtleDocument
    }

    output := {
        @required
        proposalId: Uuid

        @required
        status: ProposalStatus
    }

    // The structured 409 goes last: the OpenAPI keeps only the last error listed for a status code.
    errors: [
        NotFoundError
        ConflictError
        StudioConflictError
        ValidationError
        ServiceUnavailableError
    ]
}

/// Get create-only presigned S3 PUT URLs for a large revised proposal Turtle.
/// Each direct PUT must send `If-None-Match: *`, which is a signed S3 header,
/// and may create its artifact key only once. After every requested upload
/// succeeds, call UpdateProposal with `ontologyUploaded` / `r2rmlUploaded` set.
/// A 409, 412, or ambiguous network outcome requires requesting a fresh
/// revision and re-uploading every changed artifact; callers must not reuse the
/// prior URLs or assume that an uncertain write succeeded.
///
/// A proposal open in the Ontology designer refuses with 409 `StudioDraftOpen`: edit it in the designer.
/// A proposal that UpdateProposal would refuse for its status gets a 409 here too.
/// `StudioDraftOpen` is a `StudioConflictError`, `{"detail": {"code", "message"}}`. The other 409s are a
/// `ConflictError`, which the engine sends as `{"detail": "<message>"}`.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/upload-url", code: 200)
operation GetProposalUploadUrls {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid
    }

    output := {
        /// Revision containing both create-only upload targets. Pass this value
        /// to UpdateProposal as uploadRevisionId only after every requested PUT
        /// succeeds.
        @required
        revisionId: Uuid

        /// Create-only S3 PUT URL for the revised OWL ontology Turtle. Send
        /// `If-None-Match: *`; after 409, 412, or an ambiguous outcome, request
        /// a fresh revision rather than reusing this URL.
        @required
        ontologyPutUrl: PresignedUrl

        /// Create-only S3 PUT URL for the revised R2RML Turtle. Send
        /// `If-None-Match: *`; after 409, 412, or an ambiguous outcome, request
        /// a fresh revision rather than reusing this URL.
        @required
        r2rmlPutUrl: PresignedUrl
    }

    // The structured 409 goes last: the OpenAPI keeps only the last error listed for a status code.
    errors: [
        NotFoundError
        ConflictError
        StudioConflictError
        ValidationError
    ]
}

/// Start LLM inference of semantic constraints from the proposal's ontology.
/// Runs asynchronously (the LLM call can exceed the API-GW 29s timeout);
/// returns 202 + a job handle. Poll GetInferConstraintsJob for the result.
/// Each call starts a new job; send a `clientToken` to make a retry safe.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints", code: 202)
operation InferConstraints {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original job handle instead of
        /// starting a second job; reusing the token with different parameters is
        /// rejected with a 409.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        @required
        jobId: Uuid

        @required
        proposalId: Uuid

        /// Initial job status (pending).
        @required
        status: String
    }

    errors: [
        NotFoundError
        ConflictError
    ]
}

/// Poll an async constraint-inference job. Status is pending | running |
/// completed | failed; inferred_constraints is present once completed.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}", code: 200)
operation GetInferConstraintsJob {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        @required
        jobId: Uuid

        @required
        proposalId: Uuid

        /// Job status (pending | running | completed | failed).
        @required
        status: String

        /// Error message if status is failed.
        error: String

        /// Inferred ConstraintConfig (present once status is completed).
        inferred_constraints: Document
    }

    errors: [
        NotFoundError
    ]
}

/// Compile a reviewed ConstraintConfig into SHACL Turtle. Preview only — nothing
/// is persisted or enforced by this call; publication happens on proposal accept.
///
/// Pure computation over the request and the stored proposal; nothing is
/// persisted, so a retry is harmless and there is no `clientToken`.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints", code: 200)
operation CompileConstraints {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        /// Reviewed ConstraintConfig to compile into SHACL. At most 65536 bytes
        /// once serialized as JSON; larger configs are rejected with a 400.
        @required
        @tags(["bounded-at-runtime"])
        constraint_config: Document

        /// Optional custom SHACL Turtle to merge with the compiled shapes.
        /// Appended to the CONSTRAINTS artifact (per-value shapes).
        custom_turtle: TurtleDocument

        /// Optional custom SHACL-AF Turtle (`sh:sparql` checks and/or `sh:rule`
        /// inference rules) appended to the RULES artifact. Parse-validated: a
        /// malformed body returns 400 rather than compiling.
        custom_rules_turtle: TurtleDocument
    }

    output := {
        @required
        proposalId: Uuid

        /// Compiled SHACL shapes in Turtle format (-> constraints_shacl.ttl).
        @required
        shapes_turtle: String

        /// Compiled SHACL-AF rules in Turtle format (-> rules_shacl.ttl).
        /// Empty string when the config yields no rule and nothing was pasted.
        rules_turtle: String
    }

    errors: [
        NotFoundError
    ]
}

/// Trigger validation of a proposal — runs the configured tier validators
/// (HermiT reasoning, structural metrics, OoPS!) and returns a job ID for
/// polling. Each call starts a new job; send a `clientToken` to make a retry
/// safe.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/validate", code: 202)
operation ValidateProposal {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        /// Validator tiers to run (defaults to all three tiers if omitted).
        @length(max: 10)
        tiers: ProposalValidationTierList

        /// Optional SHACL shapes Turtle for tier-1 SHACL validation.
        shaclShapesTurtle: TurtleDocument

        /// Optional competency questions. Tier 3 does not evaluate them: it lists each one
        /// back as an info finding (CQ_NOT_EVALUATED).
        competencyQuestions: CompetencyQuestionList

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original job handle instead of
        /// starting a second validation job; reusing the token with different
        /// parameters is rejected with a 409.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        @required
        jobId: Uuid

        @required
        proposalId: Uuid

        @required
        status: ProposalValidationJobStatus

        /// Timestamp when the validation job was created.
        @required
        createdAt: String
    }

    errors: [
        NotFoundError
        ValidationError
    ]
}

/// Get a proposal validation job.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}", code: 200)
operation GetProposalValidationJob {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        @required
        jobId: Uuid

        @required
        proposalId: Uuid

        @required
        status: ProposalValidationJobStatus

        /// Timestamp when the validation job was created.
        @required
        createdAt: String

        /// Error message if status is FAILED.
        error: String

        /// Validation report (present once status is COMPLETED).
        report: ProposalValidationReport
    }

    errors: [
        NotFoundError
    ]
}

/// Repair malformed / mis-cased / aliased XSD datatype tokens in a proposal's
/// stored Turtle (e.g. `xsd:datetime` → `xsd:dateTime`, `xsd:varchar` →
/// `xsd:string`). User-initiated + consent-gated: the DatatypeTokenValidator
/// surfaces the offending tokens at validation time, and the user invokes this
/// to apply the fix. Server-authoritative (the canonical XSD map lives on the
/// server, not the client). Rewrites known-malformed tokens only — valid types
/// (incl. `xsd:date`) and unrecognized `xsd:` tokens are left untouched.
///
/// With `dryRun` true, computes and returns the same change list WITHOUT
/// persisting — used by the accept-time guard to detect unrepaired datatype
/// issues before an accept, without mutating the proposal.
///
/// A proposal open in the Ontology designer is repaired in its draft, not in the stored Turtle: the change list
/// is computed over the draft's current revision, and a repair (no `dryRun`) applies it as one change
/// set of `replace_datatype` ops, a new revision that can be undone. It needs `expectedRevision`, and
/// the output carries the draft's `revision` afterwards (unchanged when there was nothing to repair).
/// Errors carry `detail.code`: 422 `ExpectedRevisionRequired` without `expectedRevision`; 409
/// `DraftConflict` (with the current `revision`) when the draft moved on; 409 `ProposalNotEditable`
/// (with `status`) once the proposal left review; 409 `InvalidChange` when a token cannot be rewritten
/// (for example one that is not an XSD datatype). These 409s are a `StudioConflictError`,
/// `{"detail": {"code", "message", ...}}`; the other 409s are a `ConflictError`, which the engine
/// sends as `{"detail": "<message>"}`.
///
/// The stored Turtle of a proposal not open in the designer is repaired only while the proposal is
/// `pending`, `updated` or `accept_failed` (409 otherwise). A repair that the designer's open
/// overtakes is a 422 `ExpectedRevisionRequired`, as a retry would be.
///
/// Naturally idempotent, so there is no `clientToken`: a repeat finds the
/// tokens already canonical and rewrites nothing (`repairedCount` 0). For a
/// designer draft a repeat that names the revision the first repair moved
/// on from is a 409 `DraftConflict`, whose `revision` shows the repair landed.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes", code: 200)
operation RepairProposalDatatypes {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        /// When true, preview the repairs (return the change list) without
        /// persisting anything or changing the proposal's status. Defaults false.
        dryRun: Boolean

        /// Required to repair (not to preview) a proposal open in the Ontology designer: the draft revision the
        /// user reviewed. 409 `DraftConflict` when the draft moved on.
        expectedRevision: StudioRevision
    }

    output := {
        @required
        proposalId: Uuid

        /// Number of datatype tokens rewritten (0 when already clean). On a
        /// dry run this is the number that WOULD be rewritten.
        @required
        repairedCount: Integer

        /// The (before → after) rewrites applied (or, on a dry run, that would
        /// be applied), for the preview / post-repair summary.
        @required
        changes: DatatypeRepairChangeList

        /// Echoes the request mode: true when this was a non-persisting preview.
        dryRun: Boolean

        /// The designer draft's revision after the repair; absent for a proposal not open in the designer
        /// and for a dry run.
        revision: Integer
    }

    // The structured 409 goes last: the OpenAPI keeps only the last error listed for a status code.
    errors: [
        NotFoundError
        ConflictError
        StudioConflictError
        ValidationError
    ]
}

// ── Structures ──────────────────────────────────────────────────────
/// A single datatype-token rewrite applied by RepairProposalDatatypes.
structure DatatypeRepairChange {
    /// The malformed datatype IRI that was found.
    @required
    found: String

    /// The canonical XSD datatype IRI it was rewritten to.
    @required
    canonical: String
}

list DatatypeRepairChangeList {
    member: DatatypeRepairChange
}

/// Report generated after a successful induction run.
structure InductionReport {
    /// Number of tables processed during induction.
    @required
    tablesProcessed: Integer

    /// Number of columns processed during induction.
    @required
    columnsProcessed: Integer

    /// Number of novel classes created (not grounded to existing concepts).
    @required
    novelClassesCreated: Integer

    /// Concept match results produced by induction.
    @required
    matches: ConceptMatchList

    /// Ontology IDs used for grounding.
    groundingOntologiesUsed: OntologyIdList

    /// Proposal ID generated by this induction.
    inducedOntologyId: String

    /// Tables excluded from the induced ontology because they could not be
    /// processed (e.g. the generation LLM returned nothing, or its output
    /// failed to parse). Empty for strategies that never drop tables.
    droppedTables: DroppedTableList
}

/// A table that could not be processed during induction.
structure DroppedTable {
    /// Name of the table that was dropped.
    @required
    tableName: String

    /// Short failure category, e.g. "gen_llm_empty" or "parse_failed".
    @required
    reason: String
}

list DroppedTableList {
    member: DroppedTable
}

/// A single concept match result.
structure ConceptMatch {
    /// Source table the match originates from.
    @required
    sourceTable: String

    /// Stable data-source-qualified identity for the source table. New
    /// structured inductions populate this so same-named tables remain
    /// distinguishable; absent on legacy and unstructured matches.
    sourceTableIdentity: String

    /// Source column the match originates from.
    @required
    sourceColumn: String

    /// Matched class URI (null if novel).
    matchedClassUri: String

    /// Ontology ID containing the matched class.
    matchedOntologyId: String

    /// Similarity score (0.0 to 1.0).
    similarity: Float

    @required
    matchType: MatchType
}

/// Summary of an induction job (for list views).
structure InductionJobSummary {
    @required
    jobId: Uuid

    @required
    status: InductionJobStatus

    /// Timestamp when the induction job was created.
    @required
    createdAt: Timestamp

    /// Origin of this induction run — STRUCTURED for table-to-ontology runs,
    /// UNSTRUCTURED for knowledge-graph-to-ontology runs. Items lacking this
    /// attribute on read SHALL be treated as STRUCTURED for backward compatibility.
    sourceType: InductionSourceType

    /// Number of tables processed (populated after completion).
    tablesProcessed: Integer

    /// Number of novel classes created.
    novelClassesCreated: Integer

    /// Error message if failed.
    error: String
}

/// Summary of a proposal (for list views).
structure ProposalSummary {
    @required
    proposalId: Uuid

    @required
    status: ProposalStatus

    /// Ontology ID this proposal targets.
    @required
    ontologyId: String

    /// Origin of this proposal — STRUCTURED for table-to-ontology induction,
    /// UNSTRUCTURED for knowledge-graph-to-ontology induction. Items lacking
    /// this attribute on read SHALL be treated as STRUCTURED for backward
    /// compatibility.
    sourceType: InductionSourceType

    /// Proposal metadata.
    metadata: ProposalMetadata
}

/// Metadata about a proposal.
structure ProposalMetadata {
    /// Data source IDs this proposal was induced from.
    datasourceIds: DataSourceIdList

    /// Human-readable label for the induction run.
    label: String

    /// Number of tables processed during induction.
    tablesProcessed: Integer

    /// Number of columns processed during induction.
    columnsProcessed: Integer

    /// Number of novel classes created (not grounded to existing concepts).
    novelClassesCreated: Integer
}

/// Summary of an inducted data source.
structure InducedDatasource {
    @required
    datasourceId: DataSourceId

    proposalId: Uuid

    /// Ontology ID produced for this data source.
    ontologyId: String

    /// Human-readable label for the induction run.
    label: String

    /// Number of tables processed during induction.
    tablesProcessed: Integer

    /// Number of columns processed during induction.
    columnsProcessed: Integer

    /// Number of novel classes created (not grounded to existing concepts).
    novelClassesCreated: Integer
}

/// Embedding result from proposal acceptance.
structure EmbeddingResult {
    /// Number of embeddings written.
    count: Integer

    /// Name of the index the embeddings were written to.
    index: String
}

// ── Collections ─────────────────────────────────────────────────────
/// Non-empty absolute grounding target URI. Runtime validation also rejects
/// whitespace, non-printable characters, and relative references for callers
/// that bypass generated Smithy clients.
@length(min: 1, max: 2048)
string GroundingOverrideTargetUri

/// Source-table grounding choices. Values are candidate ontology class URIs.
map GroundingOverrideMap {
    key: GroundingSourceTableKey
    value: GroundingOverrideTargetUri
}

/// Source tables whose grounding should be cleared so they remain novel.
list GroundingNovelTableList {
    member: GroundingSourceTableKey
}

/// A match's sourceTableIdentity, or its bare sourceTable name.
@length(min: 1, max: 1024)
string GroundingSourceTableKey

list DataSourceIdList {
    member: DataSourceId
}

list OntologyIdList {
    member: String
}

/// Existing ontology IDs to ground an induction run against. Input-only; the
/// induced proposal reports what it actually used in `OntologyIdList`.
@length(max: 100)
list GroundingOntologyIdList {
    member: OntologyId
}

/// Natural-language competency questions a proposal is checked against.
@length(max: 100)
list CompetencyQuestionList {
    member: CompetencyQuestion
}

/// A single competency question.
@length(min: 1, max: 4096)
string CompetencyQuestion

/// An RDF Turtle document sent inline. Bounded by the 6 MB synchronous
/// request ceiling of the serving function; larger artifacts go through the
/// presigned-upload path instead.
@length(max: 6000000)
string TurtleDocument

list ConceptMatchList {
    member: ConceptMatch
}

list InductionJobSummaryList {
    member: InductionJobSummary
}

list ProposalSummaryList {
    member: ProposalSummary
}

list InducedDatasourceList {
    member: InducedDatasource
}

list ProposalIdList {
    member: Uuid
}

list StringList {
    member: String
}

// ── Proposal validation ─────────────────────────────────────────────
/// Validation tier identifier — selects which validators to run.
enum ProposalValidationTier {
    /// Tier 1: the core validators. Their findings do not block acceptance; the value
    /// keeps its earlier name.
    TIER1_BLOCKING = "tier1_blocking"

    /// Tier 2: scoring validators (findings contribute to a quality score).
    TIER2_SCORING = "tier2_scoring"

    /// Tier 3: review validators (findings surfaced for human review).
    TIER3_REVIEW = "tier3_review"
}

list ProposalValidationTierList {
    member: ProposalValidationTier
}

/// Status of a proposal validation job.
enum ProposalValidationJobStatus {
    /// The validation job is queued and has not started.
    PENDING = "pending"

    /// The validation job is running.
    RUNNING = "running"

    /// The validation job finished successfully.
    COMPLETED = "completed"

    /// The validation job failed.
    FAILED = "failed"
}

/// Severity of a single validation finding.
enum ProposalValidationSeverity {
    /// An error-level finding.
    ERROR = "error"

    /// A warning-level finding.
    WARNING = "warning"

    /// An informational finding.
    INFO = "info"
}

/// One validation finding (e.g. a HermiT inconsistency, OoPS pitfall).
structure ProposalValidationFinding {
    /// Name of the validator that produced this finding.
    @required
    validator: String

    @required
    tier: ProposalValidationTier

    @required
    severity: ProposalValidationSeverity

    /// Machine-readable code identifying the finding.
    @required
    code: String

    /// Human-readable description of the finding.
    @required
    message: String

    /// Subject IRI the finding refers to (a class/property URI).
    subject: String

    /// Structured, finding-specific payload. For MALFORMED_DATATYPE_TOKENS this
    /// carries `offenders` (a list of `{subject, predicate, found, canonical}`),
    /// `count`, and `element_count` so the UI can preview the proposed repair.
    details: Document
}

list ProposalValidationFindingList {
    member: ProposalValidationFinding
}

/// Aggregated validation report.
structure ProposalValidationReport {
    @required
    jobId: Uuid

    @required
    proposalId: Uuid

    /// Whether the proposal passed validation (no error findings).
    @required
    passed: Boolean

    /// All findings produced across the validation tiers.
    @required
    findings: ProposalValidationFindingList

    /// Validation tiers that were run.
    @required
    tiersRun: ProposalValidationTierList

    /// Timestamp when the validation report was created.
    @required
    createdAt: String
}

// ──────────────────────────────────────────────
// Foundational Ontologies
// ──────────────────────────────────────────────
/// List the curated catalog of foundational ontologies available for grounding.
///
/// Not paginated: the catalog is a fixed list compiled into the service (a
/// handful of entries), not data that grows per namespace.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontology/foundational", code: 200)
operation ListFoundationalOntologies {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid
    }

    output := {
        /// Catalog of foundational ontologies available for grounding.
        @required
        items: FoundationalOntologyList
    }
}

/// Trigger loading/embedding of a foundational ontology into the namespace.
/// Each call starts a new load job; send a `clientToken` to make a retry safe.
@http(method: "POST", uri: "/namespaces/{namespaceId}/ontology/foundational/{key}/load", code: 202)
operation LoadFoundationalOntology {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Catalog key of the foundational ontology to load.
        @required
        @httpLabel
        @length(min: 1, max: 128)
        key: String

        /// Optional idempotency token. A retry with the same token within 24
        /// hours returns the original job handle instead of starting a second
        /// load; reusing the token for a different key is rejected with a 409.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Load status for the foundational ontology.
        @required
        status: String

        /// Ontology ID assigned to the loaded foundational ontology.
        ontologyId: String

        /// Number of classes loaded.
        classCount: Integer

        /// Number of embeddings generated.
        embeddingCount: Integer
    }

    errors: [
        ValidationError
        NotFoundError
    ]
}

list FoundationalOntologyList {
    member: FoundationalOntologySummary
}

/// A foundational (reference) ontology available to ground induction against,
/// identified by its key and title, with an optional description, URI, and
/// domain tags.
structure FoundationalOntologySummary {
    /// Catalog key identifying the foundational ontology.
    @required
    key: String

    /// Display title of the foundational ontology.
    @required
    title: String

    /// Short description of the ontology's scope.
    description: String

    /// Canonical URI of the foundational ontology.
    uri: String

    /// Domain tags categorizing the ontology.
    domainTags: StringList
}

// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Ontology graph + catalog query operations.
//
// Read-only namespace-scoped queries against the ontology graph and
// catalog registry. Used by the web UI's Graph Search and Catalog views.
// Backend FastAPI routers live under packages/ontology-engine/.../catalog/.
$version: "2"

namespace com.amazon.semanticcontext.ontologygraph

use com.amazon.semanticcontext.common#ClientToken
use com.amazon.semanticcontext.common#ConflictError
use com.amazon.semanticcontext.common#NotFoundError
use com.amazon.semanticcontext.common#OntologyId
use com.amazon.semanticcontext.common#PaginatedOutput
use com.amazon.semanticcontext.common#PaginationToken
use com.amazon.semanticcontext.common#PresignedUrl
use com.amazon.semanticcontext.common#Uuid
use com.amazon.semanticcontext.common#ValidationError

// ── Catalog ─────────────────────────────────────────────────────────
/// Coarse-grained ontology category for filtering the catalog.
enum OntologyType {
    /// A foundational (upper / reference) ontology.
    FOUNDATIONAL = "foundational"

    /// An ontology induced from data sources (e.g. tables).
    INDUCED = "induced"

    /// An ontology created manually by a user.
    USER_CREATED = "user_created"

    /// An ontology file a user uploaded (the web app's upload flow).
    USER_UPLOADED = "user_uploaded"
}

/// Serialization format of an ontology file, as accepted by
/// IngestOntologyFromS3. Several spellings name the same format.
enum OntologyFileFormat {
    /// Turtle.
    TURTLE = "turtle"

    /// Turtle (file-extension spelling).
    TTL = "ttl"

    /// RDF/XML.
    RDF_XML = "rdf-xml"

    /// RDF/XML (media-type spelling).
    RDF_PLUS_XML = "rdf+xml"

    /// OWL in RDF/XML.
    OWL_XML = "owl-xml"

    /// RDF/XML (short spelling).
    XML = "xml"

    /// JSON-LD.
    JSON_LD = "json-ld"

    /// JSON-LD (file-extension spelling).
    JSONLD = "jsonld"
}

/// Key of an object in the ontology upload bucket, as issued by
/// GetOntologyUploadUrl: relative (no leading `/`), with no `..` path segment
/// and no backslash.
@length(min: 1, max: 1024)
@pattern("^(?!/)(?!(?:.*/)?\\.\\.(?:/|$))[^\\\\]+$")
string OntologyUploadKey

/// IRI of a graph vertex: an `http(s)://` IRI with a host, or a `urn:`, with
/// no whitespace or characters forbidden in a SPARQL IRI reference.
@length(min: 1, max: 2048)
@pattern("^(?:https?://[^/\\s<>\"{}|\\\\^`]|urn:)[^\\s<>\"{}|\\\\^`]*$")
string VertexIri

/// Summary of an ontology in the namespace registry.
structure OntologyRecord {
    /// Unique identifier of the ontology within the namespace.
    @required
    ontologyId: String

    /// Canonical IRI of the ontology.
    @required
    uri: String

    /// Human-readable display title.
    title: String

    /// Human-readable description of the ontology.
    description: String

    /// Category of the ontology (foundational, induced, or user_created).
    ontologyType: String

    /// Ingest lifecycle marker set by the async parse/embed worker: "pending"
    /// while ingesting, "ok" once parsed, "parse_error" on failure. Absent on
    /// legacy rows persisted before this field existed, for which a positive
    /// embeddingCount means the ingest completed.
    parseStatus: String

    /// Lifecycle status of the registry row. Set to "deleting" while an async
    /// ontology delete tears down its graph + embeddings (the row stays listed
    /// as "Delete in progress" until teardown completes, then is removed).
    /// Absent for normal, fully-materialized ontologies.
    status: String

    /// Set when an async delete's teardown failed (graph/embedding/proposal hard gate),
    /// leaving the row in status "deleting". Lets a client distinguish a stuck
    /// delete (re-issue DELETE to retry) from one still in progress. Cleared
    /// when a fresh delete starts; absent otherwise.
    deleteError: String

    /// Serialization format of the source file (e.g. turtle, rdfxml, jsonld).
    format: String

    /// Domain tags used to categorize and filter the ontology.
    domainTags: StringList

    /// Number of classes in the ontology.
    classCount: Integer

    /// Number of properties in the ontology.
    propertyCount: Integer

    /// Number of axioms in the ontology.
    axiomCount: Integer

    /// Number of vector embeddings generated for the ontology.
    embeddingCount: Integer

    /// IRI of the named graph holding the ontology's triples.
    graphUri: String

    /// Creation timestamp of the registry row.
    createdAt: String

    /// Last-updated timestamp of the registry row.
    updatedAt: String
}

list OntologyRecordList {
    member: OntologyRecord
}

list StringList {
    member: String
}

/// List ontologies registered in a namespace, one page at a time.
///
/// A page can hold fewer than `maxResults` ontologies, or none, while
/// `nextToken` is present: each request reads a bounded slice of the registry.
/// Keep paging until `nextToken` is absent.
///
/// The server also binds a legacy `skip` query parameter (an offset applied
/// before the page, up to 10000). It predates `nextToken`, is kept for existing
/// callers, and is deliberately not modelled: use `nextToken`.
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "ontologies")
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontologies", code: 200)
operation ListOntologies {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @httpQuery("ontology_type")
        ontologyType: OntologyType

        /// Filters the listing to ontologies carrying this domain tag.
        @httpQuery("domain_tag")
        @length(min: 1, max: 256)
        domainTag: String

        /// Filters the listing to the ontology with exactly this canonical IRI.
        @httpQuery("uri")
        uri: OntologyId

        /// Filters the listing to ontologies from this source registry (e.g.
        /// `induced`, `document`), exact match.
        @httpQuery("source_registry")
        @length(min: 1, max: 256)
        sourceRegistry: String

        /// Filters the listing to ontologies with this license tier (e.g.
        /// `restricted`), exact match.
        @httpQuery("license_tier")
        @length(min: 1, max: 256)
        licenseTier: String

        /// Legacy spelling of `maxResults`; `maxResults` wins when both are sent.
        @httpQuery("limit")
        @range(min: 1, max: 1000)
        limit: Integer

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of ontologies to return in one page (default 50).
        @httpQuery("maxResults")
        @range(min: 1, max: 1000)
        maxResults: Integer
    }

    output := with [PaginatedOutput] {
        /// The ontologies registered in the namespace.
        @required
        ontologies: OntologyRecordList
    }
}

/// Get a single ontology by ID.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontologies/{ontologyId}", code: 200)
operation GetOntology {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the ontology to fetch.
        @required
        @httpLabel
        ontologyId: OntologyId
    }

    output := {
        /// The requested ontology record.
        @required
        ontology: Document
    }
}

/// Delete an induced ontology and all its artifacts (graph triples,
/// vector embeddings, and registry entry) from a namespace.
///
/// Async — returns **202** immediately: the registry entry is removed
/// synchronously (so ``ListOntologies`` no longer lists it — the client-visible
/// status), then the slower Neptune named-graph DROP and per-embedding AOSS
/// teardown run in the background. Clients poll ``ListOntologies`` until the id
/// is gone. This mirrors the async accept flow and avoids the API Gateway 29s
/// integration timeout (504) on large ontologies.
///
/// The ontology id is a full IRI (contains ``://`` and ``#``), so it is passed
/// as a query parameter rather than a path label — API Gateway mangles a
/// URL-encoded ``#`` in a path segment (falls through to IAM auth → 403). This
/// mirrors the graph vertex-lookup endpoints (``/graph/class?uri=``).
///
/// Returns 409 (ConflictError) while a deployment or another ontology's delete holds the
/// namespace's deploy lock, and while a version publish runs that snapshots this ontology or
/// would land while this delete stops serving it. While an upload of this ontology runs, or may
/// still start, its delete returns 409 too. Re-issued while this ontology's own delete
/// still runs, it returns 202 without starting a second one; if that delete failed but has not
/// released the lock yet, it returns 409 until it has. An ontology that exists only in the graph
/// (no registry entry) has no row to record its delete on, so a re-issue while that delete still
/// runs returns 409, and once it has finished 404. A re-issue after a delete stopped before it
/// finished runs it again, even when the ontology's graph and registry entry are already gone.
/// While induced ontologies exist in the namespace, a non-induced ontology's delete is refused
/// with 409, except a re-issue that finishes a delete that passed that check and began its
/// teardown. A registered ontology's teardown begins with its graph drop, so a re-issue after a
/// failed drop is refused again.
@idempotent
@http(method: "DELETE", uri: "/namespaces/{namespaceId}/ontologies", code: 202)
operation DeleteOntology {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Full IRI of the ontology to delete (passed as a query parameter).
        @required
        @httpQuery("ontology_id")
        ontologyId: OntologyId
    }

    errors: [
        ConflictError
    ]
}

/// Upload an ontology file (Turtle, RDF/XML, or JSON-LD).
///
/// Not served: the API answers 501 for this path. Uploads go through
/// GetOntologyUploadUrl + IngestOntologyFromS3, which take a `clientToken`;
/// this operation therefore has none.
@http(method: "POST", uri: "/namespaces/{namespaceId}/ontologies/{ontologyId}/upload", code: 200)
operation UploadOntology {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the ontology the file belongs to.
        @required
        @httpLabel
        ontologyId: OntologyId

        /// Raw ontology file contents (Turtle, RDF/XML, or JSON-LD).
        @required
        @httpPayload
        @length(max: 6000000)
        body: Blob
    }

    output := {
        /// Result of the upload operation.
        @required
        result: Document
    }
}

/// Download an ontology as Turtle.
///
/// Returns 404 when the ontology does not exist or its graph holds no triples
/// and no cached file is available; nothing is written to the artifacts bucket
/// in that case.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontologies/{ontologyId}/download", code: 200)
operation DownloadOntology {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the ontology to download.
        @required
        @httpLabel
        ontologyId: OntologyId
    }

    output := {
        /// Presigned S3 GET URL for the ontology serialized as Turtle. The
        /// ontology is written to the artifacts bucket and served out-of-band
        /// rather than inlined, because a large induced ontology (6+ MB) would
        /// exceed the API Gateway / Lambda response limit and 502 the call.
        @required
        downloadUrl: PresignedUrl

        /// Seconds until the presigned URL expires.
        expiresInSeconds: Integer
    }
}

/// Fetch an ontology from its source URL and ingest it.
///
/// Naturally idempotent, so there is no `clientToken`: it refreshes an ontology
/// that must already be registered under `ontologyId` (404 otherwise), and a
/// repeat re-fetches into the same registry row instead of creating another.
@http(method: "POST", uri: "/namespaces/{namespaceId}/ontologies/{ontologyId}/fetch", code: 200)
operation FetchOntology {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier to register the fetched ontology under.
        @required
        @httpLabel
        ontologyId: OntologyId

        /// Source URL to fetch the ontology from. HTTPS only.
        @length(min: 1, max: 2048)
        @pattern("^https://")
        sourceUrl: String
    }

    output := {
        /// Result of the fetch-and-ingest operation.
        @required
        result: Document
    }
}

/// Generate a presigned S3 URL for ontology file upload.
@http(method: "POST", uri: "/namespaces/{namespaceId}/ontologies/upload-url", code: 200)
operation GetOntologyUploadUrl {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Name of the file to be uploaded. The server sanitizes it and keeps the
        /// first 200 characters, so the bound is generous: clients derive the
        /// name from the ontology identifier, which may itself be a long IRI.
        @required
        @length(max: 4096)
        filename: String

        /// MIME content type of the file to be uploaded.
        @length(max: 256)
        contentType: String

        /// Identifier to register the uploaded ontology under.
        ontologyId: OntologyId

        /// Human-readable display title for the ontology.
        @length(max: 1024)
        title: String
    }

    output := {
        /// Presigned S3 URL to PUT the file to.
        @required
        uploadUrl: PresignedUrl

        /// S3 object key where the file will be stored.
        @required
        s3Key: String

        /// Identifier assigned to the ontology.
        @required
        ontologyId: String
    }
}

/// Lifecycle states of an async ontology-ingest job.
enum IngestJobState {
    /// The ingest job is queued and has not started yet.
    PENDING = "pending"

    /// The ingest job is currently running.
    RUNNING = "running"

    /// Ingest finished writing; waiting for the just-written embeddings to
    /// become searchable in the (eventually-consistent) vector index before
    /// the job is reported COMPLETED.
    EMBEDDINGS_SYNC = "embeddings_sync"

    /// The ingest job finished successfully.
    COMPLETED = "completed"

    /// The ingest job failed.
    FAILED = "failed"
}

/// Counts produced once an ingest job completes.
structure IngestJobResult {
    /// Identifier of the ingested ontology.
    ontologyId: String

    /// Number of classes ingested.
    classCount: Integer

    /// Number of embeddings generated.
    embeddingCount: Integer
}

/// Async ingest job handle / status — returned by ingest-from-s3 (202) and
/// the ingest-status poll. Typed so FE/BE share one contract.
structure IngestJob {
    /// Identifier of the async ingest job.
    @required
    jobId: String

    /// Identifier of the ontology being ingested.
    @required
    ontologyId: String

    @required
    status: IngestJobState

    /// Error message when the job failed; absent otherwise.
    error: String

    result: IngestJobResult
}

/// Ingest an ontology file from S3 (async — returns 202, poll ingest-status).
///
/// Each call starts a new ingest job; send a `clientToken` to make a retry safe.
/// While an ontology delete runs in the namespace the request is refused with a
/// 409 and starts nothing; send it again once the delete has finished (a delete
/// that stopped unexpectedly holds the namespace for up to 30 minutes, and an
/// upload of the ontology it was deleting until that delete is run again; when
/// that delete left the ontology unlisted, the upload runs it again itself and is
/// refused until it has finished). It is
/// refused with a 409 too while another upload of the same ontology runs, or may
/// still start; retry once it has finished (one that stopped is reported failed
/// after 6 hours, and the ontology is then deleted before it is uploaded again).
@http(method: "POST", uri: "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3", code: 202)
operation IngestOntologyFromS3 {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier to register the ingested ontology under.
        @required
        @httpLabel
        ontologyId: OntologyId

        /// S3 object key of the uploaded ontology file, as returned by
        /// GetOntologyUploadUrl.
        @required
        s3Key: OntologyUploadKey

        /// Serialization format of the file. Inferred from the key's file
        /// extension when omitted.
        format: OntologyFileFormat

        /// Human-readable display title for the ontology.
        @length(max: 1024)
        title: String

        /// Category of the ontology. Defaults to `user_created`.
        ontologyType: OntologyType

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original result instead of
        /// starting a second ingest job; reusing the token with different
        /// parameters is rejected with a 409.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        @required
        result: IngestJob
    }
}

/// Poll ingest job status. A job still pending 10 minutes after it was recorded never started:
/// it is reported failed ("Ingest did not start; start it again."). A running one whose worker
/// has written nothing for 6 hours stopped: it is reported failed ("Ingest did not finish;
/// delete the ontology, then upload it again."), and so is its ontology's entry.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}", code: 200)
operation GetIngestStatus {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the ontology whose ingest job is being polled.
        @required
        @httpLabel
        ontologyId: OntologyId

        /// Identifier of the ingest job to poll.
        @required
        @httpLabel
        @length(min: 1, max: 128)
        jobId: String
    }

    output := {
        @required
        result: IngestJob
    }
}

// ── Graph ───────────────────────────────────────────────────────────
/// Vertex kind discriminator.
enum GraphVertexKind {
    /// An OWL/RDFS class.
    CLASS = "class"

    /// An object property (relates individuals to individuals).
    OBJECT_PROPERTY = "object-property"

    /// A datatype property (relates individuals to literal values).
    DATATYPE_PROPERTY = "datatype-property"

    /// An annotation property (metadata such as labels or comments).
    ANNOTATION_PROPERTY = "annotation-property"

    /// The ontology header node itself.
    ONTOLOGY = "ontology"

    /// A property of unspecified kind.
    PROPERTY = "property"

    /// A literal value node.
    LITERAL = "literal"

    /// A blank (anonymous) node.
    BLANK_NODE = "blank-node"

    /// A vertex whose kind could not be determined.
    UNKNOWN = "unknown"
}

/// A single result from a graph search query, identifying a matched vertex
/// by its IRI, label, kind, and the named graph it lives in.
structure GraphSearchHit {
    /// IRI of the matched vertex.
    @required
    uri: String

    /// Human-readable label of the matched vertex.
    label: String

    /// Vertex kind (class, object-property, datatype-property, etc.).
    @required
    kind: String

    /// IRIs of the named graphs the vertex is defined in. A class IRI asserted
    /// in more than one ontology (e.g. a shared IRI referenced by both
    /// schema.org and FIBO) lists every source graph, not just one.
    graphUris: StringList
}

list GraphSearchHitList {
    member: GraphSearchHit
}

/// A neighboring vertex reached by traversing an edge, identified by its IRI,
/// label, and kind.
structure GraphNeighbor {
    /// IRI of the neighboring vertex.
    @required
    uri: String

    /// Human-readable label of the neighboring vertex.
    label: String

    /// Vertex kind of the neighbor.
    @required
    kind: String
}

/// A relationship edge between two graph vertices, carrying the connecting
/// predicate, its direction, and the neighboring vertex on the other end.
structure GraphEdge {
    /// IRI of the connecting predicate.
    @required
    predicate: String

    /// Human-readable label of the predicate.
    predicateLabel: String

    /// Direction of the edge relative to the source vertex (incoming/outgoing).
    @required
    direction: String

    @required
    neighbor: GraphNeighbor
}

list GraphEdgeList {
    member: GraphEdge
}

/// A node in the ontology graph — a class, property, or individual — with its
/// IRI, kind, namespace, associated labels/comments, and outgoing edges.
structure GraphVertex {
    /// IRI of the vertex.
    @required
    uri: String

    /// Vertex kind (class, object-property, datatype-property, etc.).
    @required
    kind: String

    /// Namespace the vertex belongs to.
    @required
    namespace: String

    /// RDF types (rdf:type) declared on the vertex.
    types: StringList

    /// Human-readable labels (rdfs:label) of the vertex.
    labels: StringList

    /// Descriptive comments (rdfs:comment) on the vertex.
    comments: StringList

    /// Alternative labels (skos:altLabel) — carries source synonyms curated
    /// during enrichment and emitted onto the induced class/property.
    altLabels: StringList

    /// IRIs of the named graphs the vertex appears in.
    graphUris: StringList

    /// Whether this vertex carries ``coa:isMapped true``: it is backed by an
    /// R2RML mapping and therefore answerable by the structured Tier-2
    /// (NL-to-SPARQL / NL-to-SQL) path. Structured / table-backed classes are
    /// true; unstructured-induced and foundational classes are false (the marker
    /// is absent). A property is never true: an attribute or relationship
    /// (``owl:DatatypeProperty`` or ``owl:ObjectProperty``) that no mapping maps
    /// although one of its domains (or, for a relationship, one of its ranges) is
    /// mapped carries ``coa:isMapped false``, and structured queries leave it out.
    /// Derived from the top-level ``coa:isMapped`` triple and excluded from
    /// ``edges``.
    isMapped: Boolean

    /// Previous generations of this vertex's annotations, retired when a
    /// re-induced proposal was accepted into the same ontology. Keys are
    /// ``comments`` / ``definitions`` / ``altLabels`` / ``glossaryTerms`` /
    /// ``tags``; values are the literals
    /// that used to be live — typically the AI-generated text a steward's
    /// curation replaced. Read from the ``coa:superseded*`` history predicates.
    /// History only: NOT live content (serve and embeddings ignore it) and
    /// excluded from ``edges``. Empty when nothing has been superseded.
    superseded: SupersededAnnotations

    /// Outgoing relationship edges from this vertex. A mapped class read from
    /// one table, and a mapped attribute read from one column, also carry a
    /// ``coa:physicalName`` literal edge: the table or column name, which deploy
    /// derives from the R2RML mapping like ``coa:isMapped``. A mapped property
    /// whose domain (or range) is not the class its mapping reads it from (or
    /// joins it to) carries ``coa:mappedDomain`` (or ``coa:mappedRange``) edges to
    /// those classes, derived the same way.
    edges: GraphEdgeList
}

/// Retired annotation literals keyed by kind (``comments`` / ``definitions`` /
/// ``altLabels`` / ``glossaryTerms`` / ``tags``). See ``GraphVertex.superseded``.
map SupersededAnnotations {
    key: String
    value: StringList
}

/// Substring search over entity IRIs and labels in a namespace's graphs.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/graph/search", code: 200)
operation GraphSearch {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Substring search term matched against entity IRIs and labels. An
        /// empty value or `*` lists the namespace's entities; a value over 4000
        /// characters returns 400.
        @required
        @httpQuery("q")
        @length(max: 4000)
        q: String

        @httpQuery("kind")
        kind: GraphVertexKind

        /// Restricts results to the specified ontology's named graph.
        @httpQuery("ontology_id")
        ontologyId: OntologyId

        /// Excludes results from the specified ontology's named graph
        /// (e.g., to filter out governed metrics classes).
        @httpQuery("exclude_ontology_id")
        excludeOntologyId: OntologyId

        /// Maximum number of hits to return (the page size). Bounded because the
        /// value drives the underlying query's LIMIT clause; out-of-range values
        /// are rejected with a 400.
        @httpQuery("limit")
        @range(min: 1, max: 500)
        limit: Integer

        /// Number of leading hits to skip, for pagination. Combined with
        /// ``limit`` this yields a stable page window over the full,
        /// deterministically-ordered result set. Bounded like
        /// GetOntologyOverview's ``offset`` (the class browser pages through
        /// every class of large induced ontologies); out-of-range values are
        /// rejected with a 400.
        @httpQuery("offset")
        @range(min: 0, max: 1000000)
        offset: Integer
    }

    output := {
        /// The matching graph search hits (the requested page window).
        @required
        hits: GraphSearchHitList

        /// Total number of hits matching the query across all pages, so a
        /// client can render a known page count. Independent of ``limit`` /
        /// ``offset``.
        totalCount: Integer
    }
}

/// Look up a class vertex by IRI.
///
/// The IRI is passed as a query parameter (``?uri=…``) rather than a
/// path label to avoid double-encoding issues with slashes and hash
/// fragments common in OWL IRIs (e.g. ``http://example.org/ont#Foo``).
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/graph/class", code: 200)
operation GetGraphClass {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// IRI of the class vertex to look up.
        @required
        @httpQuery("uri")
        uri: VertexIri
    }

    output: GraphVertex

    errors: [
        NotFoundError
        ValidationError
    ]
}

/// Look up an object-property vertex by IRI (query param).
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/graph/object-property", code: 200)
operation GetGraphObjectProperty {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// IRI of the object-property vertex to look up.
        @required
        @httpQuery("uri")
        uri: VertexIri
    }

    output: GraphVertex

    errors: [
        NotFoundError
        ValidationError
    ]
}

/// Look up a datatype-property vertex by IRI (query param).
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/graph/datatype-property", code: 200)
operation GetGraphDatatypeProperty {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// IRI of the datatype-property vertex to look up.
        @required
        @httpQuery("uri")
        uri: VertexIri
    }

    output: GraphVertex

    errors: [
        NotFoundError
        ValidationError
    ]
}

// ── Ontology overview ───────────────────────────────────────────────
/// One class persisted in an ontology's named graph.
structure OntologyClassSummary {
    /// IRI of the class.
    @required
    uri: String

    /// Human-readable label (rdfs:label) of the class.
    label: String

    /// Descriptive comment (rdfs:comment) on the class.
    comment: String

    /// IRI of the previously-loaded class this class was grounded to
    /// (coa:groundedTo / skos:exactMatch / skos:closeMatch). Absent when the
    /// class is novel (net-new this induction).
    groundedTo: String

    /// "exact" or "close" when grounded via a SKOS mapping; otherwise absent.
    matchType: String

    /// IRIs of this class's direct super-classes (``rdfs:subClassOf``). Lets a
    /// caller reconstruct the taxonomy (roots + parent/child edges) from the
    /// overview alone, without an N-per-class vertex fan-out. Empty/absent for
    /// a top-level class with no loaded parent.
    subClassOf: StringList
}

list OntologyClassSummaryList {
    member: OntologyClassSummary
}

/// One property persisted in an ontology's named graph. Object properties
/// carry a class IRI in ``range`` (a relationship); datatype properties carry
/// a datatype IRI (e.g. xsd:string).
structure OntologyPropertySummary {
    /// IRI of the property.
    @required
    uri: String

    /// Human-readable label (rdfs:label) of the property.
    label: String

    /// IRI of the property's domain class.
    domain: String

    /// IRI of the property's range (a class IRI for object properties, a
    /// datatype IRI for datatype properties).
    range: String
}

list OntologyPropertySummaryList {
    member: OntologyPropertySummary
}

/// Everything persisted in one ontology's named graph, grouped for display.
/// Read from the graph store (not the registry), so it reflects the triples
/// that actually landed in the knowledge graph.
structure OntologyOverview {
    /// Identifier of the ontology.
    @required
    ontologyId: String

    /// Namespace the ontology belongs to.
    @required
    namespace: String

    /// IRI of the named graph holding the ontology's triples.
    graphUri: String

    /// Classes persisted in the ontology's named graph.
    classes: OntologyClassSummaryList

    /// Object properties — relationships between classes (domain → range class).
    objectProperties: OntologyPropertySummaryList

    /// Datatype properties — attributes of a class with a literal range.
    datatypeProperties: OntologyPropertySummaryList

    /// Total number of classes in the ontology (independent of limit/offset),
    /// so a client can show the true count while rendering one page.
    totalClasses: Integer

    /// Total number of object properties in the ontology (independent of limit/offset).
    totalObjectProperties: Integer

    /// Total number of datatype properties in the ontology (independent of limit/offset).
    totalDatatypeProperties: Integer
}

/// Enumerate the classes + properties persisted in one ontology's graph.
///
/// Reads the ontology's named graph directly, returning its classes,
/// object properties (relationships), and datatype properties. Used by the
/// web UI's induced-ontology detail view.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/graph/ontology-overview", code: 200)
operation GetOntologyOverview {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the ontology to summarize.
        @required
        @httpQuery("ontology_id")
        ontologyId: OntologyId

        /// Max entities to return per collection (classes, object properties,
        /// datatype properties are each capped independently). Bounds the
        /// response so a large ontology does not exceed the API Gateway / Lambda
        /// response limit. Omit for the server default.
        @httpQuery("limit")
        @range(min: 1, max: 10000)
        limit: Integer

        /// Zero-based offset into each collection, for paging. Combined with
        /// ``limit`` this yields a stable page window over the full ontology.
        @httpQuery("offset")
        @range(min: 0, max: 1000000)
        offset: Integer

        /// When true, return a bounded taxonomy seed instead of the full
        /// ontology: a few root classes with the largest subtrees plus a capped
        /// set of their descendants, and no properties. For a first render of a
        /// very large ontology; the rest loads on demand.
        @httpQuery("sample")
        sample: Boolean
    }

    output: OntologyOverview

    errors: [
        ValidationError
    ]
}

// ── Ontology versions ────────────────────────────────────────────────────
/// Number of an ontology version, unique and increasing within a namespace.
@range(min: 1, max: 1000000000)
integer OntologyVersionNumber

/// Identifier of an ontology deployment, as returned by DeployOntologyVersion.
@length(min: 1, max: 128)
string OntologyDeploymentId

/// Identifier of a governed metric (its name).
@length(min: 1, max: 128)
string BreakingMetricId

/// Governed-metric identifiers a deployment is allowed to break.
@length(max: 1000)
list BreakingMetricIdList {
    member: BreakingMetricId
}

/// Lifecycle states of a published ontology version.
enum OntologyVersionStatus {
    /// The version number is reserved and its snapshot is being written.
    PUBLISHING = "PUBLISHING"

    /// The snapshot is complete. The version can be deployed unless it is at or below the namespace's
    /// `resetAfterVersion`, which marks the versions of a deleted ontology as retired.
    PUBLISHED = "PUBLISHED"

    /// Publishing failed; the version number stays as a gap.
    PUBLISH_FAILED = "PUBLISH_FAILED"
}

/// Lifecycle states of an ontology deployment (deploy or rollback).
enum OntologyDeploymentStatus {
    /// The deployment is running.
    DEPLOYING = "DEPLOYING"

    /// Every deploy step completed.
    DEPLOYED = "DEPLOYED"

    /// A deploy step failed; see `partial` and `error`.
    DEPLOY_FAILED = "DEPLOY_FAILED"
}

/// Added, removed and changed IRI counts for one kind of schema element.
structure OntologyDiffCounts {
    /// Number of IRIs added.
    added: Integer

    /// Number of IRIs removed.
    removed: Integer

    /// Number of IRIs whose triples changed.
    changed: Integer
}

/// Change summary of a version against its parent version.
structure OntologyDiffSummary {
    /// Class changes.
    classes: OntologyDiffCounts

    /// Object property changes.
    objectProperties: OntologyDiffCounts

    /// Datatype property changes.
    datatypeProperties: OntologyDiffCounts
}

/// One published ontology version.
structure OntologyVersionSummary {
    /// Version number, unique and increasing within the namespace.
    @required
    version: Integer

    @required
    status: OntologyVersionStatus

    /// Version this one was built on; absent for a first version.
    parentVersion: Integer

    /// Ontology IRI shared by every version in the namespace.
    @required
    ontologyId: String

    /// How the version was produced: `PROPOSAL` (accept) or `BOOTSTRAP` (captured from a pre-versioning namespace).
    @required
    source: String

    /// Proposal whose accept produced this version.
    sourceProposalId: String

    /// Principal that published the version.
    createdBy: String

    /// ISO-8601 timestamp of publication.
    createdAt: String

    diffSummary: OntologyDiffSummary

    /// Failure reason when `status` is `PUBLISH_FAILED`.
    error: String
}

/// Ontology versions, newest first.
list OntologyVersionSummaryList {
    member: OntologyVersionSummary
}

/// A governed metric linked to a class that a deployment would remove.
structure BreakingMetric {
    /// Metric identifier (its name).
    @required
    metricId: String

    /// Display name of the metric.
    @required
    name: String

    /// IRI of the linked class the target version no longer contains.
    @required
    missingClassIri: String
}

/// Governed metrics a deployment would break.
list BreakingMetricList {
    member: BreakingMetric
}

/// A column that an ontology mapping reads and the approved source catalog does not have.
structure MissingMappedColumn {
    /// The table: the mapping's `rr:tableName`, without its SQL quotes.
    @required
    table: String

    /// The column, without its SQL quotes.
    @required
    column: String

    /// IRIs of the classes and properties whose maps read the column, sorted.
    @required
    iris: StringList
}

/// Mapped columns that the approved source catalog does not have, sorted by table, then column.
list MissingMappedColumnList {
    member: MissingMappedColumn
}

/// The tables and columns an ontology version's mapping reads that the namespace's approved source
/// catalog does not have: queries that read them fail while the version is active. They are checked as
/// the version publish checks them; a column is compared without its SQL quotes and case-insensitively.
/// A source whose re-scan waits for review is not in the approved catalog until it is approved again,
/// so its tables read as missing meanwhile.
structure CatalogGaps {
    /// Mapped tables the catalog does not have, each as the mapping's `rr:tableName` writes it.
    @required
    missingTables: StringList

    /// Mapped columns the catalog does not have, in the tables it has.
    @required
    missingColumns: MissingMappedColumnList

    /// Fixed message ("The source catalog could not be checked.") when the catalog could not be read, or
    /// not within 8 seconds, or at once while four other checks are running, in which case both lists are
    /// empty; absent when it was checked.
    error: String

    /// The code of `error`, `CATALOG_UNREADABLE`; absent when the catalog was checked.
    errorCode: String
}

/// Returned with HTTP 409 by `DeployOntologyVersion` when governed metrics would break and the
/// request did not acknowledge every one of them. The engine sends it in its FastAPI error wrapper,
/// so the fields are under `detail`: `{"detail": {"message": "...", "breakingMetrics": [...]}}`.
/// Deploy again with every one of their `metricId`s in `acknowledgedBreakingMetrics`.
@error("client")
@httpError(409)
structure BreakingMetricsConflictError {
    /// The refusal and the metrics that would break.
    @required
    detail: BreakingMetricsConflictDetail
}

/// The `detail` of a `BreakingMetricsConflictError`.
structure BreakingMetricsConflictDetail {
    /// Human-readable description of the refusal.
    @required
    message: String

    /// The governed metrics the deployment would break, each with the class the version no longer contains.
    /// Empty for a caller whose grant declares `allowedMetrics`; see `breakingMetricsHidden`.
    @required
    breakingMetrics: BreakingMetricList

    /// True when the caller's grant declares `allowedMetrics`: the refusal then names no metric and gives no
    /// count. Acknowledging needs every metric id, so such a caller cannot deploy past them. Absent otherwise.
    breakingMetricsHidden: Boolean
}

/// Per-step deployment state keyed by step name (`stage`, `swap`, `embeddings`, `registry`, `latest`, `notify`).
map DeploymentProgress {
    key: String
    value: String
}

/// Presigned GET URLs keyed by snapshot file name.
map SnapshotDownloadUrls {
    key: String
    value: String
}

/// One deploy or rollback attempt.
structure OntologyDeployment {
    /// Identifier of the deployment.
    @required
    deploymentId: String

    /// Version being deployed.
    @required
    version: Integer

    @required
    status: OntologyDeploymentStatus

    /// True when the deployment failed after the graph swap; deploy the same version again to converge.
    @required
    partial: Boolean

    @required
    progress: DeploymentProgress

    /// Principal that requested the deployment.
    requestedBy: String

    /// Failure reason when `status` is `DEPLOY_FAILED`.
    error: String

    /// ISO-8601 creation timestamp.
    createdAt: String

    /// ISO-8601 timestamp of the last update.
    updatedAt: String
}

/// List the namespace's ontology versions, newest first, one page at a time.
///
/// Keep paging until `nextToken` is absent. `activeVersion`, `latestDeployment`,
/// `servingDeployment` (the deployment that serving was left in) and
/// `resetAfterVersion` describe the namespace, not the page: every page
/// carries them, read at the time of that request.
@readonly
@paginated(inputToken: "nextToken", outputToken: "nextToken", pageSize: "maxResults", items: "versions")
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontology/versions", code: 200)
operation ListOntologyVersions {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Pagination token from a previous response.
        @httpQuery("nextToken")
        nextToken: PaginationToken

        /// Maximum number of versions to return in one page (default 50).
        @httpQuery("maxResults")
        @range(min: 1, max: 200)
        maxResults: Integer
    }

    output := with [PaginatedOutput] {
        /// This page of versions, newest first.
        @required
        versions: OntologyVersionSummaryList

        /// Version the namespace currently serves; absent when nothing is deployed, and while the namespace
        /// serves an ontology accepted before it had versions (`servesUnversionedOntology`). On every page.
        activeVersion: Integer

        /// The namespace's most recent deployment. On every page.
        latestDeployment: OntologyDeployment

        /// Latest deployment that may have changed what is served. A deployment that failed before its
        /// graph swap (`partial` false) left serving untouched and is skipped, so when this one is `partial`
        /// the graph, embeddings and VKG files are still out of step even if a later attempt failed:
        /// deploy its version again to converge. A running deployment is reported, since it may already
        /// have swapped. Absent until a deployment starts, or while every deployment failed before its swap.
        servingDeployment: OntologyDeployment

        /// Reset floor: versions at or below it belong to a deleted ontology and cannot be deployed
        /// (`DeployOntologyVersion` returns 409). Absent until a domain ontology is deleted. On every page.
        resetAfterVersion: Integer

        /// True when the namespace has no version yet and serves an ontology accepted before it had
        /// versions: its next accept, or opening one of its proposals in the Ontology designer, records
        /// that ontology as v1. Absent otherwise.
        servesUnversionedOntology: Boolean
    }
}

/// Get one ontology version: manifest, diff, download links and the governed metrics deploying it would break,
/// and with `checkCatalog` the tables and columns its mapping reads that the approved source catalog does not have.
/// A version that is not PUBLISHED has no snapshot, so its `manifest`, `diff`, `downloadUrls` and
/// `breakingMetrics` are empty. Returns 409 when a published version's snapshot is damaged or incomplete.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontology/versions/{version}", code: 200)
operation GetOntologyVersion {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Version number.
        @required
        @httpLabel
        version: OntologyVersionNumber

        /// Also compare the version's mapping with the namespace's approved source catalog and return
        /// what the catalog lacks as `catalogGaps` (default false). The comparison reads the catalog and
        /// gives up after 8 seconds, so leave it off when polling. Its answer also serves the requests for
        /// the same version for 5 seconds, so a change to the catalog can take that long to show.
        @httpQuery("checkCatalog")
        checkCatalog: Boolean
    }

    output := {
        @required
        version: OntologyVersionSummary

        /// Snapshot manifest (format version, per-file SHA-256, source proposals). Empty unless the version is PUBLISHED.
        @required
        manifest: Document

        /// Added, removed and changed IRIs per kind against the parent version. Empty unless the version is PUBLISHED.
        @required
        diff: Document

        @required
        downloadUrls: SnapshotDownloadUrls

        /// Empty for a caller whose grant declares `allowedMetrics`; see `breakingMetricsHidden`.
        @required
        breakingMetrics: BreakingMetricList

        /// True when a deploy would break governed metrics that the caller's grant does not show (it declares
        /// `allowedMetrics`); they are not in `breakingMetrics`, and no count is given. Absent otherwise.
        breakingMetricsHidden: Boolean

        /// With `checkCatalog`: the tables and columns the version's mapping reads that the approved source
        /// catalog does not have. Absent without `checkCatalog`, and for a version that has no mapping to
        /// check (one that maps no table, or is not PUBLISHED).
        catalogGaps: CatalogGaps
    }

    errors: [
        NotFoundError
        ConflictError
    ]
}

/// Deploy, or roll back to, an ontology version. Returns 202; poll `GetOntologyDeployment`.
/// Returns 409 when the version is not published, another deployment is running, the version
/// belongs to a deleted ontology (at or below `resetAfterVersion`), its ontology is a foundational,
/// uploaded or user-created ontology or the governed metrics graph (the deploy would replace it),
/// its mapping maps a class an uploaded ontology binds to a graph source (a class is answered by
/// exactly one backend), its mapping holds an `rr:sqlQuery` view or an `rr:tableName` that is not
/// a SQL identifier path, its `vkg/schema.sql` holds a statement the schema generator does not
/// write, or governed metrics would break and were not acknowledged. Returns 503
/// when the knowledge graph cannot be read to check the classes bound to graph sources; retry the
/// request.
///
/// The deploy does not compare the version's mapping with the source catalog: `GetOntologyVersion`
/// with `checkCatalog` lists the mapped tables and columns the catalog does not have, whose queries
/// fail once the version is active.
///
/// Takes no `clientToken`: a repeat while the first deployment runs is a 409, and deploying
/// the version that is already active again converges on the same served state.
///
/// A refusal for governed metrics has the body of a `BreakingMetricsConflictError`,
/// `{"detail": {"message", "breakingMetrics"}}`: deploy again with every one of their `metricId`s in
/// `acknowledgedBreakingMetrics`. The other 409s are a `ConflictError`, which the engine sends as
/// `{"detail": "<message>"}`.
@http(method: "POST", uri: "/namespaces/{namespaceId}/ontology/versions/{version}/deploy", code: 202)
operation DeployOntologyVersion {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Version number to deploy.
        @required
        @httpLabel
        version: OntologyVersionNumber

        /// Metric ids from `GetOntologyVersion.breakingMetrics` the caller accepts breaking.
        acknowledgedBreakingMetrics: BreakingMetricIdList
    }

    output := {
        /// Identifier to poll with `GetOntologyDeployment`.
        @required
        deploymentId: String
    }

    // The structured 409 goes last: the OpenAPI keeps only the last error listed for a status code.
    errors: [
        ConflictError
        BreakingMetricsConflictError
    ]
}

/// Get a deployment's status and per-step progress.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/ontology/deployments/{deploymentId}", code: 200)
operation GetOntologyDeployment {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier returned by `DeployOntologyVersion`.
        @required
        @httpLabel
        deploymentId: OntologyDeploymentId
    }

    output: OntologyDeployment

    errors: [
        NotFoundError
    ]
}

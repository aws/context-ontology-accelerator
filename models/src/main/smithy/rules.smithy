// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Governance → Rules: standalone, namespace-level CRUD for value and cross-field rules.
//
// Unlike InferConstraints/CompileConstraints (which are proposal-scoped), these
// operations manage a namespace-level Rules store that is independent of the
// proposal flow. The store persists a single ConstraintConfig JSON per namespace
// (S3-backed: ontologies/{namespace}/rules/config.json) and publishes the two
// SHACL artifacts (constraints_shacl.ttl / rules_shacl.ttl) directly, decoupled
// from proposal accept..
//
// The service definition lives in control-plane.smithy (ControlPlaneService);
// these operations are registered there. @examples live in rules-examples.smithy.
$version: "2"

namespace com.amazon.semanticcontext.ontologyinduction

use com.amazon.semanticcontext.common#ClientToken
use com.amazon.semanticcontext.common#ConflictError
use com.amazon.semanticcontext.common#NotFoundError
use com.amazon.semanticcontext.common#PaginationToken
use com.amazon.semanticcontext.common#PresignedUrl
use com.amazon.semanticcontext.common#ServiceUnavailableError
use com.amazon.semanticcontext.common#Uuid
use com.amazon.semanticcontext.common#ValidationError

// ── Local constrained primitives ────────────────────────────────────
/// A Rule's stable identifier within a namespace (server-assigned UUID).
@length(min: 1, max: 128)
string RuleId

/// Human-readable Rule name. Unique within a namespace.
@length(min: 1, max: 256)
@pattern("^[^\\n\\r\\t]+$")
string RuleName

/// An ontology class URI (IRI) a Rule targets, e.g. a :Claim shape target.
@length(min: 1, max: 2048)
string ClassUri

/// An ontology property local name or IRI a value Rule applies to.
@length(min: 1, max: 2048)
string PropertyRef

/// Human-readable description of what a Rule enforces.
@length(min: 0, max: 10000)
string RuleDescription

/// The kind of Rule: a value/shape CONSTRAINT (compiles to constraints_shacl.ttl)
/// or an inference/cross-field RULE (compiles to rules_shacl.ttl).
enum RuleKind {
    /// A value rule: one property of a class (required, datatype, range,
    /// pattern, allowed values). Compiles into constraints_shacl.ttl.
    VALUE = "value"

    /// A cross-field rule: spans several properties or derives a value
    /// (SHACL-AF sh:sparql / sh:rule). Compiles into rules_shacl.ttl.
    CROSS_FIELD = "cross_field"
}

/// Provenance of a Rule. Drives the review workflow: INFERRED and IMPORTED land
/// as pending-review and must be human-reviewed (enabled) before they publish.
enum RuleSource {
    /// Discovered from a database constraint during induction.
    DB_CONSTRAINT = "db_constraint"

    /// Inferred by the LLM from the namespace ontology (pending human review).
    LLM_INFERRED = "llm_inferred"

    /// Authored manually by a steward.
    USER_ADDED = "user_added"

    /// Generated from an imported file (pending human review).
    IMPORTED = "imported"
}

/// Review/lifecycle status of a Rule.
enum RuleStatus {
    /// Awaiting human review (INFERRED / IMPORTED land here). Not published.
    PENDING_REVIEW = "pending_review"

    /// Reviewed + enabled by a human; published to the SHACL artifact.
    ACTIVE = "active"

    /// Reviewed + disabled; retained but not published.
    DISABLED = "disabled"
}

/// A single Rule definition. `spec` is the opaque per-kind payload (a
/// PropertyConstraint-shaped JSON for constraints, or a rule spec / Turtle for
/// rules); its shape is owned by the Python ConstraintConfig model, not the wire
/// contract, mirroring how ConstraintConfig rides as a Document elsewhere.
structure Rule {
    /// Stable server-assigned identifier.
    @required
    ruleId: RuleId

    /// Human-readable, namespace-unique name.
    @required
    name: RuleName

    /// Whether this is a value rule or a cross-field rule.
    @required
    kind: RuleKind

    /// Provenance of the Rule (db / inferred / user / imported).
    @required
    source: RuleSource

    /// Review/lifecycle status.
    @required
    status: RuleStatus

    /// Ontology class URI this Rule targets (e.g. a :Claim shape).
    classUri: ClassUri

    /// Ontology property the Rule applies to (value rules).
    property: PropertyRef

    /// Human-readable description of what the Rule enforces.
    description: RuleDescription

    /// Opaque per-kind spec (PropertyConstraint JSON, or a rule spec). At most
    /// 65536 bytes serialized; larger specs are rejected with a 400.
    @tags(["bounded-at-runtime"])
    spec: Document

    /// Raw SHACL Turtle for an advanced hand-authored Rule (optional; merged
    /// verbatim into the artifact for this Rule's kind).
    turtle: TurtleDocument

    /// ISO-8601 creation timestamp (server-assigned).
    createdAt: String

    /// ISO-8601 last-update timestamp (server-assigned).
    updatedAt: String
}

/// An ordered list of Rule definitions.
list RuleList {
    member: Rule
}

/// Non-fatal warnings raised while validating/publishing a Rule.
list RuleWarningList {
    member: String
}

/// One example offending instance/row found when a Rule is validated against a
/// sample of data (a "dry-run"). Mirrors the serve-side ConformanceWarning so the
/// authoring preview renders the same focus-node detail the Playground shows.
structure DryRunViolationExample {
    /// The offending focus node (instance IRI) or, for structured data, the row
    /// identity/index that failed the shape.
    @required
    focusNode: String

    /// SHACL shape URI that flagged the violation.
    shapeUri: String

    /// Human-readable SHACL result message.
    message: String
}

list DryRunViolationExampleList {
    member: DryRunViolationExample
}

/// Terminal outcome for ONE Rule in a dry-run job. `status` is the explicit
/// four-state result the UI renders (never a bare pass/fail):
///   conforms       — no violations in the sampled data (sampleSize rows/instances)
///   violations     — violationCount offenders found (examples carries up to K)
///   not_evaluable  — nothing to validate against (empty KG / no mapping / 0 rows)
///   error          — the dry-run itself could not run (soft; Rule unchanged)
structure DryRunRuleResult {
    /// Rule this result belongs to.
    @required
    ruleId: Uuid

    /// One of: conforms | violations | not_evaluable | error.
    @required
    status: String

    /// Number of violations found in the sample (present when status=violations).
    violationCount: Integer

    /// Size of the data sample validated against (rows/instances). Always shown
    /// with a conforms/violations result so the UI never implies full-population
    /// proof ("no violations in a sample of N").
    sampleSize: Integer

    /// Up to K example offenders (present when status=violations).
    examples: DryRunViolationExampleList

    /// Why a result is not_evaluable or error (e.g. "no data for this type",
    /// "no published mapping", soft validator error). Human-readable.
    reason: String
}

list DryRunRuleResultList {
    member: DryRunRuleResult
}

// ── CRUD operations ─────────────────────────────────────────────────
/// Create a Rule in a namespace's standalone Rules store. INFERRED/IMPORTED
/// sources are rejected here (they are produced by inference/import, not created
/// directly); a manual create is USER_ADDED and defaults to ACTIVE.
@idempotent
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules", code: 201)
operation CreateRule {
    input := {
        /// Namespace that will own the Rule.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Human-readable, namespace-unique name.
        @required
        name: RuleName

        /// Whether this is a value rule or a cross-field rule.
        @required
        kind: RuleKind

        /// Ontology class URI the Rule targets.
        classUri: ClassUri

        /// Ontology property the Rule applies to.
        property: PropertyRef

        /// Human-readable description of what the Rule enforces.
        description: RuleDescription

        /// Opaque per-kind spec (PropertyConstraint JSON or rule spec).
        @tags(["bounded-at-runtime"])
        spec: Document

        /// Raw SHACL Turtle for an advanced hand-authored Rule.
        turtle: TurtleDocument

        /// Initial status: ACTIVE (the default) or DISABLED. PENDING_REVIEW is
        /// refused: review applies to inferred and imported rules, which this
        /// operation does not create.
        status: RuleStatus

        /// Optional idempotency token. A retry with the same token + parameters
        /// within 24 hours returns the original result instead of duplicating.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// The created Rule.
        @required
        rule: Rule

        /// Non-fatal validation warnings raised during creation.
        warnings: RuleWarningList
    }

    errors: [
        ValidationError
        ConflictError
        NotFoundError
        ServiceUnavailableError
    ]
}

// ── NL → rule drafting (single-sentence English → editable SHACL) ───
/// Draft a Rule from a single plain-language sentence. Runs the NL→rule
/// generator (Bedrock) and returns a DRAFT: the generated SHACL Turtle plus a
/// spec and non-fatal warnings. Persists NOTHING — the caller drops the Turtle
/// into the editable field and then calls CreateRule to save it. The drafting
/// model defaults server-side (BEDROCK_RULE_MODEL_ID); callers do not pick it.
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules/draft", code: 200)
operation DraftRule {
    input := {
        /// Namespace the draft targets (used for ontology context).
        @required
        @httpLabel
        namespaceId: Uuid

        /// The plain-language description to turn into a Rule.
        @required
        description: RuleDescription

        /// Optional target class URI to anchor the generated shape.
        classUri: ClassUri

        /// Optional target property for a single-property draft.
        property: PropertyRef
    }

    output := {
        /// The generated SHACL Turtle for the drafted Rule (editable by caller).
        turtle: TurtleDocument

        /// Opaque generated spec (PropertyConstraint / rule spec JSON).
        spec: Document

        /// Whether the draft compiled to an enforceable (automatic) Rule.
        enforceable: Boolean

        /// Bedrock model id that drafted the Rule (echoed for the review trail).
        modelId: String

        /// Non-fatal warnings (e.g. advisory-only / needs target class).
        warnings: RuleWarningList
    }

    errors: [
        ValidationError
        NotFoundError
        ServiceUnavailableError
    ]
}

/// Retrieve a single Rule by id.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/rules/{ruleId}", code: 200)
operation GetRule {
    input := {
        /// Namespace that owns the Rule.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the Rule to retrieve.
        @required
        @httpLabel
        ruleId: RuleId
    }

    output := {
        /// The requested Rule.
        @required
        rule: Rule
    }

    errors: [
        NotFoundError
    ]
}

/// Compile a single Rule to its SHACL (Turtle) fragment, on demand. Used to
/// show an EDITABLE SHACL view of a spec-based Rule (e.g. an LLM_INFERRED one)
/// that has no materialized `turtle` yet — the Turtle is normally only produced
/// at publish. Returns the Rule's stored turtle verbatim when it already has
/// one; otherwise compiles its spec with the same compilers publish uses, so
/// the Turtle shown is exactly what would be enforced. Persists NOTHING.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/rules/{ruleId}/turtle", code: 200)
operation GetRuleTurtle {
    input := {
        /// Namespace that owns the Rule.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the Rule to compile.
        @required
        @httpLabel
        ruleId: RuleId
    }

    output := {
        /// The compiled (or stored) SHACL Turtle for this Rule.
        @required
        turtle: TurtleDocument
    }

    errors: [
        NotFoundError
        ValidationError
    ]
}

/// List all Rules in a namespace (value and cross-field). Not externally
/// paginated per page in the store, but the contract carries a token for parity.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/rules", code: 200)
operation ListRules {
    input := {
        /// Namespace whose Rules to list.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Optional filter by kind (value | cross_field).
        @httpQuery("kind")
        kind: RuleKind

        /// Optional filter by status.
        @httpQuery("status")
        status: RuleStatus

        /// Maximum number of Rules to return in one page (1-1000).
        @range(min: 1, max: 1000)
        @httpQuery("maxResults")
        maxResults: Integer

        /// Opaque pagination token from a previous ListRules response.
        @httpQuery("nextToken")
        nextToken: PaginationToken
    }

    output := {
        /// The Rules in this namespace (filtered if kind/status supplied).
        @required
        rules: RuleList

        /// Pagination token for the next page, absent on the last page.
        nextToken: PaginationToken

        /// First page only: the namespace's published rule files hold rules
        /// that were not published from this store (for example, by a proposal
        /// accept). They are applied until the next PublishRules replaces them.
        publishedOutsideRules: Boolean

        /// First page only: the published rule files were emptied because the
        /// namespace's last ontology was deleted.
        ontologyRemoved: Boolean
    }

    errors: [
        NotFoundError
        ValidationError
    ]
}

/// Update a Rule (name/description/spec/turtle/status). Reviewing an
/// INFERRED/IMPORTED Rule = setting status to ACTIVE (enable) or DISABLED.
@idempotent
@http(method: "PUT", uri: "/namespaces/{namespaceId}/rules/{ruleId}", code: 200)
operation UpdateRule {
    input := {
        /// Namespace that owns the Rule.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the Rule to update.
        @required
        @httpLabel
        ruleId: RuleId

        /// New name (unchanged if omitted).
        name: RuleName

        /// New status — enabling (ACTIVE) is how an inferred/imported Rule is reviewed.
        status: RuleStatus

        /// New target class URI (unchanged if omitted).
        classUri: ClassUri

        /// New target property (unchanged if omitted).
        property: PropertyRef

        /// New description (unchanged if omitted).
        description: RuleDescription

        /// Per-kind spec fields, merged over the stored spec: a key sent here
        /// replaces that key, and a key left out keeps its stored value
        /// (unchanged if omitted).
        @tags(["bounded-at-runtime"])
        spec: Document

        /// New raw SHACL Turtle (unchanged if omitted).
        turtle: TurtleDocument

        /// The `updatedAt` of the Rule as the caller loaded it. When given and the
        /// stored Rule has changed since, the update is refused with a
        /// ConflictError (409) and nothing is saved; reload the Rule and apply the
        /// edit again. When omitted the update applies to the stored Rule.
        @length(max: 64)
        expectedUpdatedAt: String
    }

    output := {
        /// The updated Rule.
        @required
        rule: Rule

        /// Non-fatal validation warnings raised during the update.
        warnings: RuleWarningList
    }

    errors: [
        ValidationError
        ConflictError
        NotFoundError
        ServiceUnavailableError
    ]
}

/// Delete a Rule by id.
@idempotent
@http(method: "DELETE", uri: "/namespaces/{namespaceId}/rules/{ruleId}", code: 204)
operation DeleteRule {
    input := {
        /// Namespace that owns the Rule.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Identifier of the Rule to delete.
        @required
        @httpLabel
        ruleId: RuleId
    }

    output := {}

    errors: [
        NotFoundError
    ]
}

// ── Publish ─────────────────────────────────────────────────────────
/// Compile + publish the namespace's ACTIVE Rules to the two SHACL artifacts
/// (constraints_shacl.ttl / rules_shacl.ttl) in latest/. Decoupled from proposal
/// accept — this is the standalone publish path for Governance → Rules.
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules/publish", code: 200)
operation PublishRules {
    input := {
        /// Namespace whose ACTIVE Rules to compile and publish.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Must be true to publish when no rule would be published: no Rule is
        /// ACTIVE, or every ACTIVE Rule is left out at compile (for example,
        /// each targets a class the ontology no longer has). Such a publish
        /// removes every rule currently applied to the namespace, including rules
        /// published before the Rules page existed; without the flag it is
        /// refused with a ValidationError whose `code` is `confirm_empty_required`
        /// and nothing is written.
        confirmEmpty: Boolean

        /// Optional idempotency token for safe retries.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Count of value Rules published (into constraints_shacl.ttl).
        @required
        constraintsPublished: Integer

        /// Count of cross-field Rules published (into rules_shacl.ttl).
        @required
        rulesPublished: Integer

        /// Non-fatal warnings raised during compile/publish.
        warnings: RuleWarningList
    }

    // ConflictError: another publish changed the artifacts while this one ran; retry.
    errors: [
        NotFoundError
        ValidationError
        ConflictError
        ServiceUnavailableError
    ]
}

// ── Inference (standalone, namespace-level) ─────────────────────────
/// Infer Rules from the namespace's accepted ontology (not a proposal). Runs
/// the LLM asynchronously; returns 202 + a job handle. Inferred Rules land in
/// the store as LLM_INFERRED / PENDING_REVIEW for human review.
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules/infer", code: 202)
operation InferRules {
    input := {
        /// Namespace whose ontology to infer Rules from.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Optional idempotency token for safe retries.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Handle of the started inference job.
        @required
        jobId: Uuid

        /// Initial job status (pending).
        @required
        status: String
    }

    errors: [
        NotFoundError
        ConflictError
        ServiceUnavailableError
    ]
}

/// Poll an async Rule-inference job. On completion, the inferred Rules have
/// already been written to the store as PENDING_REVIEW; `inferredCount` reports
/// how many.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/rules/infer/jobs/{jobId}", code: 200)
operation GetInferRulesJob {
    input := {
        /// Namespace the inference job belongs to.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Handle of the inference job to poll.
        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        /// Handle of the inference job.
        @required
        jobId: Uuid

        /// Job status: IN_PROGRESS | COMPLETED | FAILED. Aligned with the
        /// Metrics import job status vocabulary so the async UX matches.
        @required
        status: String

        /// Error message if status is FAILED.
        error: String

        /// Structured error list if status is FAILED (parity with the Metrics
        /// import job; the UI renders the first few).
        errors: RuleWarningList

        /// Number of Rules written to the store as PENDING_REVIEW (once completed).
        inferredCount: Integer

        /// Candidate rules processed so far (metric-aligned progress counter).
        /// Infer is a single opaque pass today, so this jumps to the candidate
        /// count on completion; forward-compatible with chunked progress.
        processed: Integer

        /// Total candidate rules to process (metric-aligned progress counter).
        /// Pairs with `processed` for a "{processed}/{total}" progress readout.
        total: Integer

        /// Non-fatal advisories raised during inference — e.g. nothing could be
        /// inferred from the schema, or properties that were skipped. Parity
        /// with the import job so a zero/partial result explains itself.
        warnings: RuleWarningList
    }

    errors: [
        NotFoundError
    ]
}

// ── File import → auto-generate rules for review ────────────────────
/// Get a presigned PUT URL to upload a source file (CSV/JSON/Turtle) that will be
/// used to auto-generate Rules. After uploading, call ImportRules with the
/// returned s3Key. Mirrors the Metrics GetOsiUploadUrl pattern (bypasses the
/// API-GW body cap by uploading direct to S3).
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules/import/upload-url", code: 200)
operation GetRuleUploadUrl {
    input := {
        /// Namespace the import targets.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Original filename (used to derive the S3 key + content type).
        @required
        @length(min: 1, max: 1024)
        filename: String
    }

    output := {
        /// Presigned PUT URL to upload the source file to.
        @required
        uploadUrl: PresignedUrl

        /// S3 key to pass back to ImportRules after a successful upload.
        @required
        s3Key: String
    }

    errors: [
        ValidationError
        NotFoundError
        ServiceUnavailableError
    ]
}

/// Generate Rules from a previously uploaded file. The generated Rules are
/// written to the store as IMPORTED / PENDING_REVIEW for human review — never
/// auto-enabled. Runs synchronously for small files; a jobId is returned for
/// parity and future large async imports.
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules/import", code: 202)
operation ImportRules {
    input := {
        /// Namespace the import targets.
        @required
        @httpLabel
        namespaceId: Uuid

        /// S3 key returned by GetRuleUploadUrl.
        @required
        @length(min: 1, max: 2048)
        s3Key: String

        /// Optional idempotency token for safe retries.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Handle of the import job.
        @required
        jobId: Uuid

        /// Job status (completed for a synchronous import | in_progress).
        @required
        status: String

        /// Number of Rules generated as PENDING_REVIEW (synchronous case).
        importedCount: Integer

        /// Non-fatal warnings raised during import.
        warnings: RuleWarningList
    }

    errors: [
        ValidationError
        NotFoundError
        ServiceUnavailableError
    ]
}

/// Poll an async Rule-import job (parity with the Metrics import-job pattern).
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/rules/import/jobs/{jobId}", code: 200)
operation GetRuleImportJob {
    input := {
        /// Namespace the import job belongs to.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Handle of the import job to poll.
        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        /// Handle of the import job.
        @required
        jobId: Uuid

        /// Job status: IN_PROGRESS | COMPLETED | FAILED. Aligned with the
        /// Metrics import job status vocabulary so the async UX matches.
        @required
        status: String

        /// Error message if status is FAILED.
        error: String

        /// Structured error list if status is FAILED (parity with the Metrics
        /// import job; the UI renders the first few).
        errors: RuleWarningList

        /// Number of Rules generated as PENDING_REVIEW (once completed).
        importedCount: Integer

        /// Rules processed so far (metric-aligned progress counter). Import is
        /// a single opaque extraction pass today, so this jumps to the extracted
        /// count on completion; forward-compatible with chunked progress.
        processed: Integer

        /// Total rules to process (metric-aligned progress counter). Pairs with
        /// `processed` for a "{processed}/{total}" progress readout.
        total: Integer

        /// Count of incoming rules skipped because an identical rule already
        /// existed (no change). Surfaced so an import that imported fewer than
        /// submitted explains why. Present once completed.
        skippedUnchanged: Integer

        /// Count of incoming rules that differed from an existing rule and
        /// were added as new PENDING_REVIEW entries rather than silently
        /// overwriting. Present once completed.
        changed: Integer

        /// Non-fatal advisories raised during import (e.g. rows skipped, nothing
        /// extracted from a document). Present once completed.
        warnings: RuleWarningList
    }

    errors: [
        NotFoundError
    ]
}

// ── Dry-run: validate Rules against a sample of data (authoring-time) ──
/// Validate one or more Rules against a bounded SAMPLE of the namespace's data
/// WITHOUT publishing or enabling them. Non-destructive: never mutates Rule
/// status or the published SHACL artifacts. Pass a single ruleId to preview one
/// Rule, or omit it to dry-run all PENDING_REVIEW Rules in the namespace
/// (reviewer batch). Async — returns a job handle to poll via GetDryRunRulesJob.
@http(method: "POST", uri: "/namespaces/{namespaceId}/rules/dry-run", code: 202)
operation DryRunRules {
    input := {
        /// Namespace whose data to validate the Rule(s) against.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Optional single Rule to dry-run. When omitted, all PENDING_REVIEW
        /// Rules in the namespace are validated (batch).
        ruleId: Uuid

        /// Optional cap on the data sample size (rows/instances) to validate
        /// against. Defaults to the server's query-time sample cap so the
        /// preview matches production validation behavior.
        @range(min: 1, max: 5000)
        sampleLimit: Integer

        /// Optional idempotency token for safe retries.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        /// Handle of the started dry-run job.
        @required
        jobId: Uuid

        /// Initial job status (pending).
        @required
        status: String
    }

    errors: [
        NotFoundError
        ServiceUnavailableError
    ]
}

/// Poll an async dry-run job. The dry-run is NON-DESTRUCTIVE — no Rule status
/// or published artifact is changed; `results` carries the per-Rule four-state
/// outcome (conforms | violations | not_evaluable | error) for the UI to render.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/rules/dry-run/jobs/{jobId}", code: 200)
operation GetDryRunRulesJob {
    input := {
        /// Namespace the dry-run job belongs to.
        @required
        @httpLabel
        namespaceId: Uuid

        /// Handle of the dry-run job to poll.
        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        /// Handle of the dry-run job.
        @required
        jobId: Uuid

        /// Job status (pending | running | completed | failed). `completed` means
        /// the job finished; per-Rule success/failure lives in `results`.
        @required
        status: String

        /// Error message if the JOB itself failed (distinct from a per-Rule
        /// `error` result, which is a soft outcome inside a completed job).
        error: String

        /// Per-Rule dry-run outcomes (once completed).
        results: DryRunRuleResultList

        /// Non-fatal advisories about the job as a whole (e.g. no PENDING_REVIEW
        /// Rules to validate). Present once completed.
        warnings: RuleWarningList
    }

    errors: [
        NotFoundError
    ]
}

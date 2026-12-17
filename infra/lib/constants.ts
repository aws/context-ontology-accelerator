// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Re-export generic defaults from shared package
export {
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
  DEFAULT_EVENT_BUS_NAME,
  DEFAULT_BEDROCK_MODEL_ID,
  DEFAULT_BEDROCK_CHAT_MODEL_ID,
  DEFAULT_BEDROCK_INDUCTION_MODEL_ID,
  DEFAULT_BEDROCK_LLM_MODEL_ID,
  DEFAULT_VISION_MODEL_ID,
  DEFAULT_BEDROCK_RULE_MODEL_ID,
  DEFAULT_BEDROCK_ROUTER_MODEL_ID,
  DEFAULT_GRAPH_BASE_URI,
  DEFAULT_URN_PREFIX,
  DEFAULT_VOCAB_PREFIX,
  DEFAULT_DZ_TYPE_PREFIX,
  BRAND,
  CONNECTOR_TAG_KEY,
  CONNECTOR_TAG_VALUE,
  CONNECTOR_SPILL_KMS_TAG_KEY,
  CONNECTOR_SPILL_KMS_TAG_VALUE,
  CONNECTOR_SPILL_KEY_GLOB,
} from "@coa/shared";

/** Document-search relevance threshold the router uses (serve's DOC_SIGNAL_MIN_SCORE).
 *  Calibrated for the default embedding model (Cohere Embed v4); pinned to the
 *  Python fallback in coa_serve/config.py by test/model-id-defaults.test.ts. */
export const DEFAULT_DOC_SIGNAL_MIN_SCORE = 0.41;

/** Document standout margin the router uses (serve's DOC_SIGNAL_STANDOUT_MARGIN):
 *  how far the top relevant document must lead the next relevant one for a figure
 *  question to escalate to deep reasoning. Calibrated for the default embedding
 *  model (Cohere Embed v4); pinned to the Python fallback in coa_serve/config.py
 *  by test/model-id-defaults.test.ts. */
export const DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN = 0.02;

/** CDK context key names. */
export const CTX_RESOURCE_PREFIX = "resource_prefix";
export const CTX_ENV = "env";
export const CTX_PROJECT_TAG = "project_tag";
export const CTX_IDP_TYPE = "idpType";
export const CTX_CALLBACK_URLS = "callbackUrls";
export const CTX_LOGOUT_URLS = "logoutUrls";
export const CTX_GRAPH_BASE_URI = "graph_base_uri";
export const CTX_EVENT_SOURCE_PREFIX = "event_source_prefix";
export const CTX_LAMBDA_RESERVED_CONCURRENCY = "lambda_reserved_concurrency";
/** Bedrock Guardrails safeguard tier for both guardrails: "classic" (default) or "standard". */
export const CTX_GUARDRAIL_TIER = "guardrail_tier";
/** System-defined guardrail profile for the Standard tier, e.g. "apac.guardrail.v1:0". */
export const CTX_GUARDRAIL_PROFILE = "guardrail_profile";
export const CTX_PREFER_IPV4 = "prefer_ipv4";
/** How entry points are exposed: "public" (default) or "private" (#1769). */
export const CTX_DEPLOYMENT_MODE = "deployment_mode";
/** Private mode: comma-separated CIDRs allowed to reach the internal ALB. */
export const CTX_INGRESS_CIDRS = "ingress_cidrs";
/** Private mode: optional Route 53 private hosted zone ID for the ALB record. */
export const CTX_PRIVATE_ZONE_ID = "private_zone_id";
/** Private mode: REGIONAL WAF on the internal ALB, "on" (default) or "off". */
export const CTX_PRIVATE_WAF = "private_waf";
/** Private mode with `vpc_id`: the imported VPC's bedrock-agentcore interface endpoint. */
export const CTX_AGENTCORE_VPC_ENDPOINT_ID = "agentcore_vpc_endpoint_id";
/** Deployment-level gate for standalone agent registration and access. */
export const CTX_AGENT_ACCESS_ENABLED = "agent_access_enabled";

/** Default values when context keys are not provided. */
export const DEFAULT_PROJECT_TAG = "semantic-context";

/**
 * Default reserved concurrency for the VKG reload Lambda. The reservation
 * bounds the function's blast radius; it is NOT load-bearing for a
 * single-tenant deployment. Set the
 * `lambda_reserved_concurrency` context to `0` to omit the reservation
 * entirely — required on accounts whose Lambda concurrent-executions quota
 * (`L-B99A9384`) is at the reduced default of 10, where reserving any
 * concurrency drops unreserved capacity below the account minimum and CDK
 * rolls back. See external-docs/content/deploying.md.
 */
export const DEFAULT_LAMBDA_RESERVED_CONCURRENCY = 5;
export const DEFAULT_CALLBACK_URLS = ["https://localhost/authenticate/"];
export const DEFAULT_LOGOUT_URLS = ["https://localhost/"];
export const DEFAULT_GROUP_CLAIM = "cognito:groups";

/**
 * OAuth scopes every client (web app, MCP proxy) requests from the IdP. Extra
 * scopes from `oidcSettings.extraScopes` are appended to these; the three
 * standard OIDC scopes are always requested. A custom scope an IdP needs to
 * emit a claim (e.g. an Okta group scope) goes in `extraScopes`.
 */
export const DEFAULT_OIDC_SCOPES: readonly string[] = [
  "openid",
  "email",
  "profile",
];

/** Default initial Cognito user attributes. */
export const DEFAULT_ADMIN_USERNAME = "nobody@amazon.com";
export const DEFAULT_ADMIN_GROUP = "Admin";

export const DEFAULT_ADMIN_EMAIL = "nobody@amazon.com";

/** Default admin role name for claim mappings. */
export const DEFAULT_ADMIN_ROLE = "platform-admin";

/** Unified SourceStatus — used by SourcesStack pipeline and API. */
export const SourceStatus = {
  REGISTERED: "REGISTERED",
  SCANNING: "SCANNING",
  ENRICHING: "ENRICHING",
  PENDING_REVIEW: "PENDING_REVIEW",
  COMPLETED: "COMPLETED",
  APPROVED: "APPROVED",
  SCAN_FAILED: "SCAN_FAILED",
  STOPPING: "STOPPING",
  SCAN_STOPPED: "SCAN_STOPPED",
  STOP_FAILED: "STOP_FAILED",
  DELETING: "DELETING",
  DELETED: "DELETED",
  DELETE_FAILED: "DELETE_FAILED",
} as const;

/** KG Build extraction modes. */
export const ExtractionMode = {
  CONTINUOUS: "continuous",
  SEPARATED: "separated",
} as const;

/** Default per-file size limit in MB for the preprocessing task. */
export const DEFAULT_MAX_FILE_SIZE_MB = 200;

/**
 * Stage-wide default request throttle applied to every method via the
 * stage-level throttle. Deliberately far below the AWS account default (10,000 rps / 5,000
 * burst) — a conservative front-door ceiling. Soft: overridable per deploy via
 * `ApiStackProps.throttleRateLimit` / `throttleBurstLimit`.
 */
export const DEFAULT_THROTTLE_RATE_LIMIT = 50;
export const DEFAULT_THROTTLE_BURST_LIMIT = 100;

/**
 * Tighter per-operation throttle for "expensive" operations — those that launch
 * long-running async jobs (Fargate induction, source scans, LLM constraint
 * inference) or perform heavy graph writes. Applied per-method so a single
 * caller hammering one expensive route cannot consume the whole stage-wide
 * budget and starve cheap reads (best practice: per-operation throttling).
 * Soft: overridable via `ApiStackProps.expensiveThrottleRateLimit` / `...Burst`.
 */
export const DEFAULT_EXPENSIVE_THROTTLE_RATE_LIMIT = 5;
export const DEFAULT_EXPENSIVE_THROTTLE_BURST_LIMIT = 10;

/**
 * The security headers the REST API's answers carry, with their values: every
 * answer but the CORS preflights, which Smithy's mocks answer with the CORS
 * headers alone. API Gateway sends a Lambda proxy answer as its Lambda wrote
 * it, so the Lambdas write these themselves (`security_headers()` in
 * libs/common/src/coa_common/response.py, the same values), the 501 stub
 * included, whose code the stack writes. The stack puts them on what API
 * Gateway answers itself: GET /health and the DEFAULT_4XX and DEFAULT_5XX
 * gateway responses. X-Frame-Options and Referrer-Policy take the web app's
 * values (public-ui-construct.ts).
 */
export const API_SECURITY_HEADERS: Readonly<Record<string, string>> = {
  "Strict-Transport-Security": "max-age=63072000; includeSubDomains; preload",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Cache-Control": "no-store",
};

/**
 * Expensive API operations that receive the tighter per-operation throttle.
 * `path` matches the Smithy/OpenAPI route; `method` is the HTTP verb. Only
 * routes actually present in the served OpenAPI spec are wired (see ApiStack),
 * so stale entries here are silently skipped rather than throttling nothing.
 */
export const EXPENSIVE_API_OPERATIONS: ReadonlyArray<{
  readonly method: string;
  readonly path: string;
}> = [
  // Ontology induction — launches a multi-minute Fargate + Bedrock job.
  { method: "POST", path: "/namespaces/{namespaceId}/induce" },
  // Source rescan — launches a Step Functions scan/enrichment pipeline.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/sources/{sourceId}/rescan",
  },
  // Document ingestion stop — launches a run cleanup workflow (ECS graph cleanup).
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/sources/{sourceId}/stop",
  },
  // Metric OSI import — launches an import worker job.
  { method: "POST", path: "/namespaces/{namespaceId}/import-osi" },
  // Unified file import/validation and namespace export share one expensive tier per operation.
  { method: "POST", path: "/namespaces/{namespaceId}/import-metrics" },
  { method: "GET", path: "/namespaces/{namespaceId}/export-metrics" },
  // Constraint inference — LLM-backed async job.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints",
  },
  // Proposal validation — LLM-backed async job.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/validate",
  },
  // Constraint compilation — heavy synchronous compute.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints",
  },
  // Proposal accept — heavy graph write (ingests the accepted ontology).
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/accept",
  },
  // Ontology version deploy: starts an async graph swap + embedding rebuild.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/ontology/versions/{version}/deploy",
  },
  // Ontology designer message: runs an agent turn of up to 25 Bedrock tool calls.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages",
  },
  // Ontology designer query: up to 20 s of Neptune work, after loading the draft graph.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/studio/queries",
  },
  // VKG SPARQL (Ontology designer query console): translates, then runs SQL on the sources.
  { method: "POST", path: "/namespaces/{namespaceId}/sparql" },
  // Ontology designer question check: an agent turn, like a message.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check",
  },
  // Ontology designer question suggestions: an agent turn, like a message.
  {
    method: "POST",
    path: "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions",
  },
  // Metric evaluation — runs composed SQL on the customer's warehouse within the request.
  { method: "POST", path: "/namespaces/{namespaceId}/evaluate-metrics" },
];

/**
 * Default WAF rate-based rule limit: max requests per rolling 5-minute window
 * per source IP before that IP is blocked. Per-entity edge throttle that
 * protects the auth layer from anonymous floods before Cognito ever runs.
 * Generous for a legitimate single user, well under the stage-wide budget
 * (50 rps ≈ 15,000 / 5 min). Soft: overridable via `WafWebAclProps.rateLimit`.
 */
export const DEFAULT_WAF_RATE_LIMIT_PER_5MIN = 2000;

/** Base URL for per-namespace Neptune named graphs (ontology-engine convention). */
export const DEFAULT_GRAPH_URI_BASE = "https://ontology-workbench.local";

/**
 * AOSS vector collection — single source of truth for the collection name,
 * combined with the deployment prefix+env via `prefixed()` in the storage stack.
 * Embedding indices ({collection}-{namespace}) are scoped under this collection;
 * services derive their index prefix from the exported collection name so writers
 * and readers cannot drift.
 */
export const VECTOR_COLLECTION_SUFFIX = "vector-store";

/** Default extraction configuration — mirrors constants.py. */
export const DEFAULT_EXTRACTION_CONFIG = {
  extraction_mode: ExtractionMode.CONTINUOUS,
  use_batch_inference: "true",
  enable_versioning: "true",
  enable_proposition_extraction: "true",
  // Corpus-derived entity-class vocabulary; see graph_build.py.
  infer_entity_classifications: "true",
  // Explicit vocabulary (JSON-encoded list); "[]" means no explicit list, use
  // infer or the toolkit default depending on the flag above.
  preferred_entity_classifications: "[]",
  // Textract TABLES routing off by default.
  enable_table_extraction: "false",
  // "0" means "use the graphrag-toolkit default (256 / 25)".
  chunk_size: "0",
  chunk_overlap: "0",
  delete_prev_versions: "false",
} as const;

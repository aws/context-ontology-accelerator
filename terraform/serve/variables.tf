variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`); also the runtime's ENVIRONMENT."
  type        = string
}

variable "aws_region" {
  description = "Region the stack deploys to."
  type        = string
}

variable "project_tag" {
  description = "Value of the `Project` tag on every resource (CDK context `project_tag`)."
  type        = string
  default     = "semantic-context"
}

variable "graph_base_uri" {
  description = "GRAPH_BASE_URI of the function and the runtime (CDK context `graph_base_uri`, brandEnv in infra/lib/utils/brand-env.ts)."
  type        = string
  # DEFAULT_GRAPH_BASE_URI in libs/ts-shared/src/constants.ts.
  default = "http://coa.amazon.com"
}

variable "event_source_prefix" {
  description = "EVENT_SOURCE_PREFIX of the function and the runtime (CDK context `event_source_prefix`). Empty means resource_prefix, as in resolveContext."
  type        = string
  default     = ""
}

variable "playground" {
  description = "CDK context `playground`. On, the stack publishes the runtime role as `/<prefix>/<env>/serve/runtime-role-arn` (publishQueryConsumerRole in infra/bin/app.ts); off (`-c serve=true`), the metric Lambda stays the query consumer."
  type        = bool
  default     = true
}

# The pre-built image mode of serve-stack.ts. Without context_manager_image_uri the CDK builds
# packages/context-manager as a DockerImageAsset, which this root does not model (Terraform builds
# no images).

variable "context_manager_image_uri" {
  description = "Pre-built Context Manager image URI, <account>.dkr.ecr.<region>.amazonaws.com/<repo>[:<tag>] (CDK context `context_manager_image_uri`). The runtime pulls it as is; the pull grant is on the repository parsed from it."
  type        = string

  # parseEcrImageUri in infra/lib/utils/ecr-utils.ts: a host of at least six dot-separated parts,
  # the 2nd and 3rd `dkr` and `ecr`, and a non-empty repository before the last `:`.
  validation {
    condition     = can(regex("^[^/.]*\\.dkr\\.ecr(\\.[^/.]*){3,}/([^:].*|:.*:.*)$", var.context_manager_image_uri))
    error_message = "context_manager_image_uri must be <account>.dkr.ecr.<region>.amazonaws.com/<repository>[:<tag>], got: ${var.context_manager_image_uri}"
  }
}

# The deploy config (SSM `/<prefix>/config`) fields the stack reads.

variable "bedrock_llm_model_id" {
  description = "Query model, BEDROCK_MODEL_ID (deploy config `bedrockLlmModelId`)."
  type        = string
  # DEFAULT_BEDROCK_LLM_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.anthropic.claude-sonnet-5"

  # modelArns in infra/lib/aspects/deny-bedrock.ts.
  validation {
    condition     = can(regex("^[a-zA-Z0-9._:/-]{1,256}$", var.bedrock_llm_model_id))
    error_message = "Bedrock grants require literal model IDs, got: ${var.bedrock_llm_model_id}"
  }
}

variable "bedrock_embed_model_id" {
  description = "Embedding model, BEDROCK_EMBED_MODEL_ID (deploy config `bedrockEmbedModelId`); must match what doc-kg-build ingested with."
  type        = string
  # DEFAULT_BEDROCK_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.cohere.embed-v4:0"

  validation {
    condition     = can(regex("^[a-zA-Z0-9._:/-]{1,256}$", var.bedrock_embed_model_id))
    error_message = "Bedrock grants require literal model IDs, got: ${var.bedrock_embed_model_id}"
  }
}

variable "bedrock_router_model_id" {
  description = "Query router's intent-classifier model, ROUTER_MODEL_ID (deploy config `bedrockRouterModelId`). Null: the CDK default inside the US, the chat model elsewhere (effectiveRouterModelId)."
  type        = string
  default     = null

  validation {
    condition     = var.bedrock_router_model_id == null || can(regex("^[a-zA-Z0-9._:/-]{1,256}$", coalesce(var.bedrock_router_model_id, "x")))
    error_message = "Bedrock grants require literal model IDs, got: ${(var.bedrock_router_model_id == null ? "" : var.bedrock_router_model_id)}"
  }
}

variable "bedrock_chat_model_id" {
  description = "Chat model (deploy config `bedrockChatModelId`); read here only outside the US, where an unset bedrock_router_model_id follows it. Null when the config has none."
  type        = string
  default     = null

  validation {
    condition     = var.bedrock_chat_model_id == null || can(regex("^[a-zA-Z0-9._:/-]{1,256}$", coalesce(var.bedrock_chat_model_id, "x")))
    error_message = "Bedrock grants require literal model IDs, got: ${(var.bedrock_chat_model_id == null ? "" : var.bedrock_chat_model_id)}"
  }
}

# docSignalMinScore / docSignalStandoutMargin in serve-stack.ts: a number from 0 to 1, checked at
# deploy so a bad value fails the deploy, not the runtime.

variable "doc_signal_min_score" {
  description = "Document-search score at or above which a document counts as relevant to a question, DOC_SIGNAL_MIN_SCORE (deploy config `docSignalMinScore`). Calibrated for the default embedding model."
  type        = number
  # DEFAULT_DOC_SIGNAL_MIN_SCORE in infra/lib/constants.ts.
  default = 0.41

  validation {
    condition     = var.doc_signal_min_score >= 0 && var.doc_signal_min_score <= 1
    error_message = "docSignalMinScore must be a number from 0 to 1, got ${var.doc_signal_min_score}"
  }
}

variable "doc_signal_standout_margin" {
  description = "How far the top relevant document must lead the next for a figure question to escalate to deep reasoning, DOC_SIGNAL_STANDOUT_MARGIN (deploy config `docSignalStandoutMargin`)."
  type        = number
  # DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN in infra/lib/constants.ts.
  default = 0.02

  validation {
    condition     = var.doc_signal_standout_margin >= 0 && var.doc_signal_standout_margin <= 1
    error_message = "docSignalStandoutMargin must be a number from 0 to 1, got ${var.doc_signal_standout_margin}"
  }
}

variable "allowed_override_models" {
  description = "Per-request model overrides (deploy config `allowedOverrideModels`). Empty: dev allows any model, other environments the query model only."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.allowed_override_models : can(regex("^[a-zA-Z0-9._:/-]{1,256}$", m))])
    error_message = "Bedrock grants require literal model IDs: ${join(", ", var.allowed_override_models)}"
  }
}

variable "guardrail_tier" {
  description = "Safeguard tier, `classic` or `standard`, case-insensitive (CDK context `guardrail_tier`). Set it as in the guardrail root."
  type        = string
  default     = "classic"

  # resolveGuardrailTier in infra/lib/context.ts.
  validation {
    condition     = contains(["classic", "standard"], lower(trimspace(var.guardrail_tier)))
    error_message = "guardrail_tier must be \"classic\" or \"standard\", got: ${var.guardrail_tier}"
  }
  validation {
    condition     = lower(trimspace(var.guardrail_tier)) != "standard" || trimspace(var.guardrail_profile) != ""
    error_message = "guardrail_tier=standard needs guardrail_profile set to a system-defined guardrail profile id such as \"apac.guardrail.v1:0\""
  }
}

variable "guardrail_profile" {
  description = "System-defined guardrail profile (CDK context `guardrail_profile`). Set, the Bedrock role may also ApplyGuardrail on it in every Region (guardrailProfileResources)."
  type        = string
  default     = ""

  validation {
    condition     = trimspace(var.guardrail_profile) == "" || can(regex("^[a-z]+(?:-[a-z]+)*\\.guardrail\\.v[0-9]+:[0-9]+$", trimspace(var.guardrail_profile)))
    error_message = "guardrail_profile must be a system-defined guardrail profile id such as \"apac.guardrail.v1:0\", got: ${var.guardrail_profile}"
  }
}

# Network reach of the runtime.

variable "jdbc_peer_cidrs" {
  description = "Peered-VPC CIDRs the runtime reaches on the JDBC ports 5432, 3306, 1433 and 5439 (CDK context `jdbc_peer_cidrs`, comma-separated there)."
  type        = list(string)
  default     = []
}

variable "jdbc_tgw_cidrs" {
  description = "Transit Gateway CIDRs the runtime reaches on the JDBC ports (CDK context `jdbc_tgw_cidrs`, comma-separated there)."
  type        = list(string)
  default     = []
}

# RDF_SPARQL graph sources.

variable "graph_source_neptune_clusters" {
  description = "Neptune cluster resource ids (cluster-...) the runtime may read as graph sources (CDK context `graph_source_neptune_clusters`, comma-separated there). The CDK's `export:<name>` form is not modelled."
  type        = list(string)
  default     = []

  # graphSourceNeptuneClusters in infra/lib/utils/graph-source-clusters.ts.
  validation {
    condition     = alltrue([for id in var.graph_source_neptune_clusters : can(regex("^cluster-[A-Z0-9]+$", trimspace(id)))])
    error_message = "graph_source_neptune_clusters must be Neptune cluster resource ids (cluster-...), not names, ARNs or patterns: ${join(", ", var.graph_source_neptune_clusters)}"
  }
}

variable "serve_graph_tier1" {
  description = "SERVE_GRAPH_TIER1 (CDK context `serve_graph_tier1`). Null leaves it unset (off)."
  type        = string
  default     = null
}

# The governed metric features.

variable "serve_tier1_route_seconds" {
  description = "SERVE_TIER1_ROUTE_SECONDS, the most one governed Tier 1 call may take (CDK context `serve_tier1_route_seconds`). Null: serve's own default, 130 s, which the stack emits no variable for. Below resolve_timeout_s."
  type        = number
  default     = null

  validation {
    condition     = var.serve_tier1_route_seconds == null || (floor(coalesce(var.serve_tier1_route_seconds, 1)) == coalesce(var.serve_tier1_route_seconds, 1) && coalesce(var.serve_tier1_route_seconds, 1) >= 1 && coalesce(var.serve_tier1_route_seconds, 1) < tonumber(var.resolve_timeout_s))
    error_message = "serve_tier1_route_seconds must be a whole number of seconds below resolve_timeout_s."
  }
}

variable "serve_tier1_refresh_interval_s" {
  description = "SERVE_TIER1_REFRESH_INTERVAL_S, whole seconds in [60, 86400] (CDK context `serve_tier1_refresh_interval_s`). Null: the runtime default."
  type        = string
  default     = null

  # refreshInterval in serve-stack.ts.
  validation {
    condition     = var.serve_tier1_refresh_interval_s == null || try(can(regex("^[0-9]+$", var.serve_tier1_refresh_interval_s)) && tonumber(var.serve_tier1_refresh_interval_s) >= 60 && tonumber(var.serve_tier1_refresh_interval_s) <= 86400, false)
    error_message = "serve_tier1_refresh_interval_s must be whole seconds in [60, 86400]; got ${jsonencode(var.serve_tier1_refresh_interval_s)}"
  }
}

variable "serve_tier1_llm_matcher" {
  description = "CDK context `serve_tier1_llm_matcher`: on (the default), TIER1_MATCHER_MODE=cascade with TIER1_MATCHER_MODEL_ID the query model; off, spacy."
  type        = bool
  default     = true
}

# Runtime settings passed through as environment variables. Each defaults to the CDK default; the
# ones whose default is null are absent from the runtime's environment unless set, as in the CDK.

variable "redshift_serve_database" {
  description = "REDSHIFT_SERVE_DATABASE (CDK context `redshift_serve_database`)."
  type        = string
  default     = "dev"
}

variable "tier3_strategy" {
  description = "TIER3_STRATEGY (CDK context `tier3_strategy`)."
  type        = string
  default     = "lexical-baseline"
}

variable "lexical_retriever_strategy" {
  description = "LEXICAL_RETRIEVER_STRATEGY (CDK context `lexical_retriever_strategy`)."
  type        = string
  default     = "topic_beam"
}

variable "serve_guardrails_disabled" {
  description = "SERVE_GUARDRAILS_DISABLED, benchmark only (CDK context `serve_guardrails_disabled`). Null: unset. Refused in prod when it opts in."
  type        = string
  default     = null

  validation {
    condition     = var.env != "prod" || !contains(["1", "true", "on", "yes"], lower(trimspace((var.serve_guardrails_disabled == null ? "" : var.serve_guardrails_disabled))))
    error_message = "SERVE_GUARDRAILS_DISABLED cannot be enabled in prod"
  }
}

variable "router_enabled" {
  description = "ROUTER_ENABLED, the query routing rollback switch (CDK context `router_enabled`); `false` answers every request through the tier cascade. Null: unset, routing on."
  type        = string
  default     = null
}

# The runtime SHACL switches (shaclSwitchEnv in serve-stack.ts): SHACL_* set to "true" or "false"
# only when given; the code defaults are validation, graph and Deep Reasoning checks on, blocking off.

variable "shacl_validation_enabled" {
  description = "SHACL_VALIDATION_ENABLED, the runtime SHACL validation kill switch (CDK context `shacl_validation_enabled`). Null: unset, the runtime default."
  type        = string
  default     = null

  validation {
    condition     = var.shacl_validation_enabled == null || contains(["true", "1", "yes", "false", "0", "no"], lower(trimspace((var.shacl_validation_enabled == null ? "" : var.shacl_validation_enabled))))
    error_message = "CDK context shacl_validation_enabled=${(var.shacl_validation_enabled == null ? "" : var.shacl_validation_enabled)} is not a boolean; use true/1/yes or false/0/no."
  }
}

variable "shacl_blocking" {
  description = "SHACL_BLOCKING: withhold rows that fail a rule (CDK context `shacl_blocking`). Null: unset, the runtime default."
  type        = string
  default     = null

  validation {
    condition     = var.shacl_blocking == null || contains(["true", "1", "yes", "false", "0", "no"], lower(trimspace((var.shacl_blocking == null ? "" : var.shacl_blocking))))
    error_message = "CDK context shacl_blocking=${(var.shacl_blocking == null ? "" : var.shacl_blocking)} is not a boolean; use true/1/yes or false/0/no."
  }
}

variable "shacl_graph_validation_enabled" {
  description = "SHACL_GRAPH_VALIDATION_ENABLED: the namespace-graph check on Tier-3 answers (CDK context `shacl_graph_validation_enabled`). Null: unset, the runtime default."
  type        = string
  default     = null

  validation {
    condition     = var.shacl_graph_validation_enabled == null || contains(["true", "1", "yes", "false", "0", "no"], lower(trimspace((var.shacl_graph_validation_enabled == null ? "" : var.shacl_graph_validation_enabled))))
    error_message = "CDK context shacl_graph_validation_enabled=${(var.shacl_graph_validation_enabled == null ? "" : var.shacl_graph_validation_enabled)} is not a boolean; use true/1/yes or false/0/no."
  }
}

variable "shacl_dr_validation_enabled" {
  description = "SHACL_DR_VALIDATION_ENABLED: the row check on Deep Reasoning tool results (CDK context `shacl_dr_validation_enabled`). Null: unset, the runtime default."
  type        = string
  default     = null

  validation {
    condition     = var.shacl_dr_validation_enabled == null || contains(["true", "1", "yes", "false", "0", "no"], lower(trimspace((var.shacl_dr_validation_enabled == null ? "" : var.shacl_dr_validation_enabled))))
    error_message = "CDK context shacl_dr_validation_enabled=${(var.shacl_dr_validation_enabled == null ? "" : var.shacl_dr_validation_enabled)} is not a boolean; use true/1/yes or false/0/no."
  }
}

variable "serve_nl2sql_graph_expand" {
  description = "SERVE_NL2SQL_GRAPH_EXPAND (CDK context `serve_nl2sql_graph_expand`). Null: unset, the runtime default."
  type        = string
  default     = null
}

variable "serve_nl2sql_graph_expand_max_tables" {
  description = "SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES (CDK context `serve_nl2sql_graph_expand_max_tables`). Null: unset."
  type        = string
  default     = null
}

variable "serve_deep_reasoning_default_options" {
  description = "DEEP_REASONING_DEFAULT_OPTIONS (CDK context `serve_deep_reasoning_default_options`). Null: unset."
  type        = string
  default     = null
}

variable "serve_vkg_translation_timeout_s" {
  description = "SERVE_VKG_TRANSLATION_TIMEOUT_S (CDK context `serve_vkg_translation_timeout_s`). Null: unset."
  type        = string
  default     = null
}

variable "deep_reasoning_time_budget_s" {
  description = "DEEP_REASONING_TIME_BUDGET_S (CDK context `deep_reasoning_time_budget_s`)."
  type        = string
  default     = "110"
}

variable "deep_reasoning_per_tool_timeout_s" {
  description = "DEEP_REASONING_PER_TOOL_TIMEOUT_S (CDK context `deep_reasoning_per_tool_timeout_s`), passed as given."
  type        = string
  default     = "45"

  # secondsContext in serve-stack.ts.
  validation {
    condition     = try(tonumber(var.deep_reasoning_per_tool_timeout_s) > 0, false)
    error_message = "deep_reasoning_per_tool_timeout_s must be a positive number of seconds, got \"${var.deep_reasoning_per_tool_timeout_s}\""
  }
}

variable "deep_reasoning_synthesis_reserve_s" {
  description = "DEEP_REASONING_SYNTHESIS_RESERVE_S (CDK context `deep_reasoning_synthesis_reserve_s`)."
  type        = string
  default     = "25"
}

variable "deep_reasoning_ontology_timeout_s" {
  description = "DEEP_REASONING_ONTOLOGY_TIMEOUT_S in seconds (CDK context `deep_reasoning_ontology_timeout_s`); below deep_reasoning_per_tool_timeout_s."
  type        = number
  default     = 6

  validation {
    condition     = var.deep_reasoning_ontology_timeout_s > 0
    error_message = "deep_reasoning_ontology_timeout_s must be a positive number of seconds, got \"${var.deep_reasoning_ontology_timeout_s}\""
  }
  validation {
    condition     = try(var.deep_reasoning_ontology_timeout_s < tonumber(var.deep_reasoning_per_tool_timeout_s), true)
    error_message = "deep_reasoning_ontology_timeout_s (${var.deep_reasoning_ontology_timeout_s}) must be below deep_reasoning_per_tool_timeout_s (${var.deep_reasoning_per_tool_timeout_s})"
  }
}

variable "neptune_timeout_s" {
  description = "NEPTUNE_TIMEOUT in seconds (CDK context `neptune_timeout_s`)."
  type        = number
  default     = 8

  validation {
    condition     = var.neptune_timeout_s > 0
    error_message = "neptune_timeout_s must be a positive number of seconds, got \"${var.neptune_timeout_s}\""
  }
}

variable "deep_reasoning_sufficiency_min_confidence" {
  description = "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE (CDK context `deep_reasoning_sufficiency_min_confidence`). Null: serve's code default, 0, with no variable set."
  type        = string
  default     = null
}

variable "deep_reasoning_progress_similarity_threshold" {
  description = "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD (CDK context `deep_reasoning_progress_similarity_threshold`). Null: serve's code default, 0, with no variable set."
  type        = string
  default     = null
}

variable "deep_reasoning_stability_steps" {
  description = "DEEP_REASONING_STABILITY_STEPS (CDK context `deep_reasoning_stability_steps`). Null: serve's code default, 2, with no variable set."
  type        = string
  default     = null
}

variable "deep_reasoning_stop_telemetry" {
  description = "DEEP_REASONING_STOP_TELEMETRY (CDK context `deep_reasoning_stop_telemetry`). Null: serve's code default, false, with no variable set."
  type        = string
  default     = null
}

variable "resolve_timeout_s" {
  description = "RESOLVE_TIMEOUT_S (CDK context `resolve_timeout_s`): serve's whole-request budget, above the governed route cap (serve_tier1_route_seconds) and the MCP server's wait above it (infra/lib/utils/metric-timeouts.ts)."
  type        = string
  default     = "200"
}

variable "tier1_metric_timeout_s" {
  description = "TIER1_METRIC_TIMEOUT_S (CDK context `tier1_metric_timeout_s`)."
  type        = string
  default     = "35"
}

variable "cedar_fail_open_no_roles" {
  description = "SCL_CEDAR_FAIL_OPEN_NO_ROLES (CDK context `cedar_fail_open_no_roles`, on only for the string \"true\"). Refused in prod."
  type        = bool
  default     = false

  validation {
    condition     = !(var.cedar_fail_open_no_roles && var.env == "prod")
    error_message = "SCL_CEDAR_FAIL_OPEN_NO_ROLES cannot be enabled in prod"
  }
}

variable "query_integration_timeout_s" {
  description = "Whole-second metric integration timeout, shared by the api, metric-service and serve roots. Values above 29 require a Regional REST API and an approved integration timeout quota."
  type        = number
  default     = 29
  nullable    = false

  validation {
    condition     = floor(var.query_integration_timeout_s) == var.query_integration_timeout_s && var.query_integration_timeout_s >= 29 && var.query_integration_timeout_s <= 120
    error_message = "query_integration_timeout_s must be a whole number from 29 through 120."
  }
}

variable "deployment_mode" {
  description = "How COA is exposed (CDK context `deployment_mode`): public, or private (#1769): the AgentCore runtime accepts calls only through COA's bedrock-agentcore VPC endpoint."
  type        = string
  default     = "public"

  validation {
    condition     = contains(["public", "private"], var.deployment_mode)
    error_message = "deployment_mode must be one of public, private."
  }
}

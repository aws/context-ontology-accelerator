variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`)."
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
  description = "GRAPH_BASE_URI of every function (CDK context `graph_base_uri`, BrandEnvAspect in infra/lib/utils/brand-env.ts)."
  type        = string
  # DEFAULT_GRAPH_BASE_URI in libs/ts-shared/src/constants.ts.
  default = "http://coa.amazon.com"
}

variable "event_source_prefix" {
  description = "EVENT_SOURCE_PREFIX of every function (CDK context `event_source_prefix`). Empty means resource_prefix, as in resolveContext."
  type        = string
  default     = ""
}

variable "ui_domain" {
  description = "UI custom domain (CDK context `ui_domain`). Set, ALLOWED_ORIGIN and the OSI bucket's CORS origin are https://<ui_domain>; empty, `*`. The CDK app uses it only when every custom-domain key is set (allowedOrigin in infra/bin/app.ts)."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires a UI custom domain for CORS.
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS: set ui_domain."
  }
}

variable "playground" {
  description = "CDK context `playground`. Off, the stack publishes the metric API role as `/<prefix>/<env>/serve/runtime-role-arn`, the query consumer the sources pipeline grants (publishQueryConsumerRole in infra/bin/app.ts); on, the serve root publishes it."
  type        = bool
  default     = true
}

# The deploy config's fields (SSM /<prefix>/config, passed as MetricServiceStackProps).

variable "bedrock_embed_model_id" {
  description = "Embedding model, BEDROCK_MODEL_ID (deploy config `bedrockEmbedModelId`)."
  type        = string
  # DEFAULT_BEDROCK_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.cohere.embed-v4:0"

  # parseDeploymentConfig in infra/lib/utils/model-region.ts rejects a model id with whitespace.
  validation {
    condition     = trimspace(var.bedrock_embed_model_id) != "" && !can(regex("\\s", var.bedrock_embed_model_id))
    error_message = "bedrock_embed_model_id must be a model id without whitespace, got: \"${var.bedrock_embed_model_id}\""
  }
}

variable "metric_grant_mode" {
  description = "How metric reads apply the caller's allowedMetrics grant, METRIC_GRANT_MODE (deploy config `metricGrantMode`): `strict` hides a denied metric, `report` serves it and logs what strict would hide, until metric_grant_report_until."
  type        = string
  default     = "strict"

  validation {
    condition     = contains(["strict", "report"], var.metric_grant_mode)
    error_message = "metricGrantMode must be \"strict\" or \"report\", got \"${var.metric_grant_mode}\""
  }
}

variable "metric_grant_report_until" {
  description = "When report mode ends, YYYY-MM-DD (read as 00:00Z) or YYYY-MM-DDTHH:MM:SSZ, passed unchanged as METRIC_GRANT_REPORT_UNTIL (CDK context `metric_grant_report_until`). Report mode requires it; strict mode ignores it."
  type        = string
  default     = ""

  # metricGrantReportUntil in metric-service-stack.ts: a real instant in one of the two forms.
  validation {
    condition = var.metric_grant_mode != "report" || (
      (can(regex("^\\d{4}-\\d{2}-\\d{2}$", var.metric_grant_report_until)) && can(formatdate("YYYY", "${var.metric_grant_report_until}T00:00:00Z"))) ||
      (can(regex("^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}Z$", var.metric_grant_report_until)) && can(formatdate("YYYY", var.metric_grant_report_until)))
    )
    error_message = "metricGrantMode \"report\" needs metric_grant_report_until, when report mode ends (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ), got \"${var.metric_grant_report_until}\"; see the 'Metric grants' section of external-docs/content/deploying.md"
  }
}

# The stack's context settings.

variable "metric_api_data_buckets" {
  description = "Buckets outside `<prefix>-<env>-*` whose S3-backed Glue tables the metric API reads (CDK context `metric_api_data_buckets`, comma-separated there)."
  type        = list(string)
  default     = []

  # metricApiDataBuckets in metric-service-stack.ts; blank entries are dropped.
  validation {
    condition     = alltrue([for b in var.metric_api_data_buckets : trimspace(b) == "" || can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", trimspace(b)))])
    error_message = "metric_api_data_buckets must be S3 bucket names, not patterns: ${join(", ", var.metric_api_data_buckets)}"
  }
}

variable "metric_api_glue_databases" {
  description = "Glue databases outside `<prefix>_<env>_*` whose tables the metric API reads (CDK context `metric_api_glue_databases`, comma-separated there)."
  type        = list(string)
  default     = []

  # metricApiGlueDatabases in metric-service-stack.ts; blank entries are dropped.
  validation {
    condition     = alltrue([for d in var.metric_api_glue_databases : trimspace(d) == "" || can(regex("^[a-z0-9_]+$", trimspace(d)))])
    error_message = "metric_api_glue_databases must be Glue database names, not patterns: ${join(", ", var.metric_api_glue_databases)}"
  }
}

variable "graph_source_neptune_clusters" {
  description = "Neptune cluster resource ids (cluster-...) the metric API may read as graph sources (CDK context `graph_source_neptune_clusters`, comma-separated there). The CDK's `export:<name>` form is not modelled."
  type        = list(string)
  default     = []

  # graphSourceNeptuneClusters in infra/lib/utils/graph-source-clusters.ts; blank entries are dropped.
  validation {
    condition     = alltrue([for id in var.graph_source_neptune_clusters : trimspace(id) == "" || can(regex("^cluster-[A-Z0-9]+$", trimspace(id)))])
    error_message = "graph_source_neptune_clusters must be Neptune cluster resource ids (cluster-...), not names, ARNs or patterns."
  }
}

variable "metric_api_graph_neptune_endpoint" {
  description = "Neptune endpoint host the metric API's graph executor reads, COA_GRAPH_NEPTUNE_ENDPOINT (CDK context `metric_api_graph_neptune_endpoint`). Null: unset. The CDK's `export:<name>` form is not modelled."
  type        = string
  default     = null

  # metricApiGraphNeptuneEndpoint in infra/lib/utils/metric-graph-endpoint.ts.
  validation {
    condition     = var.metric_api_graph_neptune_endpoint == null || can(regex("^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)(?:\\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$", trimspace(coalesce(var.metric_api_graph_neptune_endpoint, "-")))) && length(trimspace(coalesce(var.metric_api_graph_neptune_endpoint, "-"))) <= 253
    error_message = "metric_api_graph_neptune_endpoint must be a Neptune endpoint host"
  }
  validation {
    condition     = var.metric_api_graph_neptune_endpoint == null || length(compact([for id in var.graph_source_neptune_clusters : trimspace(id)])) > 0
    error_message = "metric_api_graph_neptune_endpoint needs non-empty graph_source_neptune_clusters"
  }
}

variable "deny_bedrock" {
  description = "No Bedrock in the account (CDK context `deny_bedrock`): every role gets the DenyBedrock aspect's two Deny statements."
  type        = bool
  default     = false

  # assertEmbeddingModelOpen in infra/lib/aspects/deny-bedrock.ts.
  validation {
    condition     = !var.deny_bedrock || contains(["us.cohere.embed-v4:0", "amazon.titan-embed-text-v2:0"], var.bedrock_embed_model_id)
    error_message = "deny_bedrock: embedding model ${var.bedrock_embed_model_id} is not one of us.cohere.embed-v4:0, amazon.titan-embed-text-v2:0; every embedding call would be denied"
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

variable "metric_api_timeout_s" {
  description = "The metric API Lambda's timeout in seconds, 30 to 900 (CDK context `metric_api_timeout_s`). A direct invocation is bounded by this and the budget, not by API Gateway's 29 s."
  type        = number
  default     = 150
  nullable    = false

  validation {
    condition     = floor(var.metric_api_timeout_s) == var.metric_api_timeout_s && var.metric_api_timeout_s >= 30 && var.metric_api_timeout_s <= 900
    error_message = "metric_api_timeout_s must be a whole number of seconds from 30 through 900."
  }
  validation {
    condition     = var.metric_api_timeout_s >= var.query_integration_timeout_s + 1
    error_message = "metric_api_timeout_s must leave a second after the REST integration (query_integration_timeout_s) to return."
  }
}

variable "metric_api_memory_mb" {
  description = "The metric API Lambda's memory in MB, 128 to 10240 (CDK context `metric_api_memory_mb`). Lambda CPU scales with memory: one vCPU at 1769 MB."
  type        = number
  default     = 1769
  nullable    = false

  validation {
    condition     = floor(var.metric_api_memory_mb) == var.metric_api_memory_mb && var.metric_api_memory_mb >= 128 && var.metric_api_memory_mb <= 10240
    error_message = "metric_api_memory_mb must be a whole number of MB from 128 through 10240."
  }
}

variable "metric_mcp_budget_s" {
  description = "METRIC_MCP_BUDGET_S, the longest a direct invocation may work (CDK context `metric_mcp_budget_s`). Null: 140, or 5 s under metric_api_timeout_s when lower. At least 5 s under metric_api_timeout_s."
  type        = number
  default     = null

  validation {
    condition     = var.metric_mcp_budget_s == null || (floor(coalesce(var.metric_mcp_budget_s, 1)) == coalesce(var.metric_mcp_budget_s, 1) && coalesce(var.metric_mcp_budget_s, 1) >= 1 && coalesce(var.metric_mcp_budget_s, 1) <= var.metric_api_timeout_s - 5)
    error_message = "metric_mcp_budget_s must be a whole number of seconds, at least 5 s under metric_api_timeout_s."
  }
}

variable "metric_graph_source_timeout_s" {
  description = "METRIC_GRAPH_SOURCE_TIMEOUT_S, a registered graph source's own query ceiling (CDK context `metric_graph_source_timeout_s`). Null: the direct budget + 5 s."
  type        = number
  default     = null

  validation {
    condition     = var.metric_graph_source_timeout_s == null || (floor(coalesce(var.metric_graph_source_timeout_s, 1)) == coalesce(var.metric_graph_source_timeout_s, 1) && coalesce(var.metric_graph_source_timeout_s, 1) >= 1 && coalesce(var.metric_graph_source_timeout_s, 1) <= var.metric_api_timeout_s)
    error_message = "metric_graph_source_timeout_s must be a whole number of seconds, at most metric_api_timeout_s."
  }
}

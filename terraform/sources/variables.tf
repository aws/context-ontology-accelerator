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
  description = "GRAPH_BASE_URI of every function and container (CDK context `graph_base_uri`, BrandEnvAspect in infra/lib/utils/brand-env.ts)."
  type        = string
  # DEFAULT_GRAPH_BASE_URI in libs/ts-shared/src/constants.ts.
  default = "http://coa.amazon.com"
}

variable "event_source_prefix" {
  description = "EVENT_SOURCE_PREFIX of every function and container (CDK context `event_source_prefix`). Empty means resource_prefix, as in resolveContext."
  type        = string
  default     = ""
}

variable "ui_domain" {
  description = "UI custom domain (CDK context `ui_domain`). Set, ALLOWED_ORIGIN and the data bucket's CORS origin are https://<ui_domain>; empty, `*`. The CDK app uses it only when every custom-domain key is set (allowedOrigin in infra/bin/app.ts)."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires a UI custom domain for CORS.
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS: set ui_domain."
  }
}

# The deploy config's Bedrock model fields (SSM /<prefix>/config, passed as SourcesStackProps).

variable "bedrock_chat_model_id" {
  description = "Chat model of table enrichment, KG build and document ingestion (deploy config `bedrockChatModelId`)."
  type        = string
  # DEFAULT_BEDROCK_CHAT_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
}

variable "bedrock_vision_model_id" {
  description = "Model the preprocessing task reads PDF pages with (deploy config `bedrockVisionModelId`)."
  type        = string
  # DEFAULT_VISION_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "global.anthropic.claude-sonnet-5-5"
}

variable "bedrock_embed_model_id" {
  description = "Embedding model of the KG build (deploy config `bedrockEmbedModelId`)."
  type        = string
  # DEFAULT_BEDROCK_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.cohere.embed-v4:0"
}

variable "bedrock_embed_dimensions" {
  description = "Embedding dimensions of the KG build (deploy config `bedrockEmbedDimensions`)."
  type        = number
  default     = 1024

  validation {
    condition     = floor(var.bedrock_embed_dimensions) == var.bedrock_embed_dimensions && var.bedrock_embed_dimensions > 0
    error_message = "bedrock_embed_dimensions must be a positive integer, got: ${var.bedrock_embed_dimensions}"
  }
}

variable "deny_bedrock" {
  description = "No Bedrock in the account (CDK context `deny_bedrock`): no guardrail grants or guardrail SSM reads (bedrockGuardrails false), and every role gets the DenyBedrock aspect's two Deny statements."
  type        = bool
  default     = false

  # assertEmbeddingModelOpen in infra/lib/aspects/deny-bedrock.ts.
  validation {
    condition     = !var.deny_bedrock || contains(["us.cohere.embed-v4:0", "amazon.titan-embed-text-v2:0"], var.bedrock_embed_model_id)
    error_message = "deny_bedrock: embedding model ${var.bedrock_embed_model_id} is not one of us.cohere.embed-v4:0, amazon.titan-embed-text-v2:0; every embedding call would be denied"
  }
}

variable "guardrail_tier" {
  description = "Safeguard tier of the guardrails, `classic` or `standard`, case-insensitive (CDK context `guardrail_tier`). Set it as in the guardrail root; here it only checks guardrail_profile."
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
  description = "System-defined guardrail profile, e.g. `apac.guardrail.v1:0` (CDK context `guardrail_profile`). Set, the ApplyGuardrail grants also name it (guardrailProfileResources)."
  type        = string
  default     = ""

  validation {
    condition     = trimspace(var.guardrail_profile) == "" || can(regex("^[a-z]+(?:-[a-z]+)*\\.guardrail\\.v[0-9]+:[0-9]+$", trimspace(var.guardrail_profile)))
    error_message = "guardrail_profile must be a system-defined guardrail profile id such as \"apac.guardrail.v1:0\", got: ${var.guardrail_profile}"
  }
}

variable "graph_source_neptune_clusters" {
  description = "Neptune cluster resource ids (cluster-...) the graph verify may probe (CDK context `graph_source_neptune_clusters`, comma-separated there). The CDK's `export:<name>` form is not modelled."
  type        = list(string)
  default     = []

  # graphSourceNeptuneClusters in infra/lib/utils/graph-source-clusters.ts; blank entries are dropped.
  validation {
    condition     = alltrue([for id in var.graph_source_neptune_clusters : trimspace(id) == "" || can(regex("^cluster-[A-Z0-9]+$", trimspace(id)))])
    error_message = "graph_source_neptune_clusters must be Neptune cluster resource ids (cluster-...), not names, ARNs or patterns."
  }
}

# The preprocessing task's and the ingestion admission's context keys (positiveIntegerContext in
# sources-stack.ts: a positive integer, at most the bound the task enforces where it has one).

variable "vision_concurrency" {
  description = "Concurrent vision page reads per PDF, and the Bedrock client's pool size (VISION_CONCURRENCY); raise it only with the model's tokens-per-minute quota (CDK context `vision_concurrency`)."
  type        = number
  default     = 25

  validation {
    condition     = floor(var.vision_concurrency) == var.vision_concurrency && var.vision_concurrency > 0
    error_message = "vision_concurrency must be a positive integer, got: ${var.vision_concurrency}"
  }
  validation {
    condition     = var.vision_concurrency <= 256
    error_message = "vision_concurrency must be at most 256, got: ${var.vision_concurrency}"
  }
}

variable "vision_max_tokens" {
  description = "Output token cap of a vision page read (VISION_MAX_TOKENS), only lower than the task's own ceiling, for a model with a smaller output limit. Null leaves it unset (CDK context `vision_max_tokens`)."
  type        = number
  default     = null

  validation {
    condition     = var.vision_max_tokens == null || try(floor(var.vision_max_tokens) == var.vision_max_tokens && var.vision_max_tokens > 0, false)
    error_message = "vision_max_tokens must be a positive integer, got: ${coalesce(var.vision_max_tokens, 0)}"
  }
  validation {
    condition     = var.vision_max_tokens == null || try(var.vision_max_tokens <= 128000, false)
    error_message = "vision_max_tokens must be at most 128000, got: ${coalesce(var.vision_max_tokens, 0)}"
  }
}

variable "vision_page_limit" {
  description = "Pages read by vision per PDF (VISION_PAGE_LIMIT). Null leaves it unset (CDK context `vision_page_limit`)."
  type        = number
  default     = null

  validation {
    condition     = var.vision_page_limit == null || try(floor(var.vision_page_limit) == var.vision_page_limit && var.vision_page_limit > 0, false)
    error_message = "vision_page_limit must be a positive integer, got: ${coalesce(var.vision_page_limit, 0)}"
  }
}

variable "vision_max_output_mb_per_pdf" {
  description = "Vision output cap per PDF in MiB (VISION_MAX_OUTPUT_BYTES_PER_PDF, in bytes) (CDK context `vision_max_output_mb_per_pdf`)."
  type        = number
  default     = 128

  validation {
    condition     = floor(var.vision_max_output_mb_per_pdf) == var.vision_max_output_mb_per_pdf && var.vision_max_output_mb_per_pdf > 0
    error_message = "vision_max_output_mb_per_pdf must be a positive integer, got: ${var.vision_max_output_mb_per_pdf}"
  }
}

variable "extraction_num_threads_per_worker" {
  description = "Extraction threads per KG build worker (EXTRACTION_NUM_THREADS_PER_WORKER) (CDK context `extraction_num_threads_per_worker`)."
  type        = number
  default     = 16

  validation {
    condition     = floor(var.extraction_num_threads_per_worker) == var.extraction_num_threads_per_worker && var.extraction_num_threads_per_worker > 0
    error_message = "extraction_num_threads_per_worker must be a positive integer, got: ${var.extraction_num_threads_per_worker}"
  }
}

variable "doc_ingestion_max_concurrency" {
  description = "Document ingestions running at once; the trigger admits no more (MAX_ACTIVE_EXECUTIONS) (CDK context `doc_ingestion_max_concurrency`)."
  type        = number
  default     = 2

  validation {
    condition     = floor(var.doc_ingestion_max_concurrency) == var.doc_ingestion_max_concurrency && var.doc_ingestion_max_concurrency > 0
    error_message = "doc_ingestion_max_concurrency must be a positive integer, got: ${var.doc_ingestion_max_concurrency}"
  }
}

variable "db_scan_enrichment_timeout_minutes" {
  description = "Timeout of the database scan's enrichment task; the state machine's is 2 minutes more (CDK context `dbScanEnrichmentTimeoutMinutes`)."
  type        = number
  default     = 120

  validation {
    condition     = var.db_scan_enrichment_timeout_minutes > 0
    error_message = "db_scan_enrichment_timeout_minutes must be a positive number, got: ${var.db_scan_enrichment_timeout_minutes}"
  }
}

variable "doc_run_cleanup_quiescence_seconds" {
  description = "Wait of the run cleanup before it reads the stopped run's rows (CDK context `docRunCleanupQuiescenceSeconds`)."
  type        = number
  default     = 300

  validation {
    condition     = floor(var.doc_run_cleanup_quiescence_seconds) == var.doc_run_cleanup_quiescence_seconds && var.doc_run_cleanup_quiescence_seconds > 90
    error_message = "doc_run_cleanup_quiescence_seconds must be an integer above 90 (the 60 s KG heartbeat plus the 30 s ECS stop timeout), got: ${var.doc_run_cleanup_quiescence_seconds}"
  }
}

variable "cdk_cfn_exec_role_name" {
  description = "Role exempted, with the sources API role, from the unexpected Databricks parameter write alarm (CDK context `cdk_cfn_exec_role_name`). Empty means the default CDK bootstrap execution role, cdk-hnb659fds-cfn-exec-role-<account>-<region>."
  type        = string
  default     = ""
}

# The pre-built image mode of sources-stack.ts: the CDK takes it per image when its *_image_uri
# key and both ECR repository keys are set; otherwise it builds the image from a Dockerfile as an
# asset, which this root does not model (Terraform builds no images).

variable "ecr_repository_arn" {
  description = "ARN of the ECR repository holding the three images (CDK context `ecr_repository_arn`). The image URIs' account and region come from it."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:ecr:[a-z0-9-]+:[0-9]{12}:repository/.+$", var.ecr_repository_arn))
    error_message = "ecr_repository_arn '${var.ecr_repository_arn}' is not an ECR repository ARN (arn:<partition>:ecr:<region>:<account>:repository/<name>)."
  }
}

variable "ecr_repository_name" {
  description = "Name of the ECR repository holding the three images (CDK context `ecr_repository_name`)."
  type        = string

  validation {
    condition     = trimspace(var.ecr_repository_name) != ""
    error_message = "ecr_repository_name must be set: this root models only the pre-built image mode."
  }
}

variable "sources_db_enrichment_image_uri" {
  description = "Pre-built database enrichment image (CDK context `sources_db_enrichment_image_uri`). Only the part after its last `:` is used, as the tag in ecr_repository_name. The task runs on X86_64, so the image must be linux/amd64."
  type        = string

  validation {
    condition     = trimspace(var.sources_db_enrichment_image_uri) != ""
    error_message = "sources_db_enrichment_image_uri must be set: this root models only the pre-built image mode."
  }
}

variable "sources_kg_build_image_uri" {
  description = "Pre-built document KG build image (CDK context `sources_kg_build_image_uri`). Only the part after its last `:` is used, as the tag in ecr_repository_name. The task runs on X86_64, so the image must be linux/amd64."
  type        = string

  validation {
    condition     = trimspace(var.sources_kg_build_image_uri) != ""
    error_message = "sources_kg_build_image_uri must be set: this root models only the pre-built image mode."
  }
}

variable "sources_preprocessing_image_uri" {
  description = "Pre-built document preprocessing image (CDK context `sources_preprocessing_image_uri`). Only the part after its last `:` is used, as the tag in ecr_repository_name. The task runs on X86_64, so the image must be linux/amd64."
  type        = string

  validation {
    condition     = trimspace(var.sources_preprocessing_image_uri) != ""
    error_message = "sources_preprocessing_image_uri must be set: this root models only the pre-built image mode."
  }
}

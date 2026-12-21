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
  description = "UI custom domain (CDK context `ui_domain`). Set, the API proxy's ALLOWED_ORIGIN is https://<ui_domain>; empty, `*`. The CDK app uses it only when every custom-domain key is set (allowedOrigin in infra/bin/app.ts)."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires a UI custom domain for CORS.
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS: set ui_domain."
  }
}

# The deploy config's Bedrock model fields (SSM /<prefix>/config, passed as OntologyStackProps).
# parseDeploymentConfig in infra/lib/utils/model-region.ts rejects a model id with whitespace.

variable "bedrock_embed_model_id" {
  description = "Embedding model, BEDROCK_EMBED_MODEL_ID (deploy config `bedrockEmbedModelId`)."
  type        = string
  # DEFAULT_BEDROCK_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.cohere.embed-v4:0"

  validation {
    condition     = trimspace(var.bedrock_embed_model_id) != "" && !can(regex("\\s", var.bedrock_embed_model_id))
    error_message = "bedrock_embed_model_id must be a model id without whitespace, got: \"${var.bedrock_embed_model_id}\""
  }
}

variable "bedrock_embed_dimensions" {
  description = "Embedding dimensions, OSS_DIMENSIONS and BEDROCK_EMBED_DIMENSIONS (deploy config `bedrockEmbedDimensions`)."
  type        = number
  default     = 1024

  validation {
    condition     = floor(var.bedrock_embed_dimensions) == var.bedrock_embed_dimensions && var.bedrock_embed_dimensions > 0
    error_message = "bedrock_embed_dimensions must be a positive integer, got: ${var.bedrock_embed_dimensions}"
  }
}

variable "bedrock_induction_llm_model_id" {
  description = "Induction and description model, LLM_MODEL_ID and DESCRIPTION_LLM_MODEL_ID (deploy config `bedrockInductionLlmModelId`)."
  type        = string
  # DEFAULT_BEDROCK_INDUCTION_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.anthropic.claude-sonnet-5"

  validation {
    condition     = trimspace(var.bedrock_induction_llm_model_id) != "" && !can(regex("\\s", var.bedrock_induction_llm_model_id))
    error_message = "bedrock_induction_llm_model_id must be a model id without whitespace, got: \"${var.bedrock_induction_llm_model_id}\""
  }
}

variable "bedrock_chat_model_id" {
  description = "Chat model, BEDROCK_CHAT_MODEL_ID (deploy config `bedrockChatModelId`)."
  type        = string
  # DEFAULT_BEDROCK_CHAT_MODEL_ID in libs/ts-shared/src/constants.ts.
  default = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

  validation {
    condition     = trimspace(var.bedrock_chat_model_id) != "" && !can(regex("\\s", var.bedrock_chat_model_id))
    error_message = "bedrock_chat_model_id must be a model id without whitespace, got: \"${var.bedrock_chat_model_id}\""
  }
}

variable "bedrock_grounding_llm_model_id" {
  description = "Grounding rerank model, GROUNDING_LLM_MODEL_ID (deploy config `bedrockGroundingLlmModelId`). Null means bedrock_chat_model_id, as in the stack."
  type        = string
  default     = null

  validation {
    condition     = var.bedrock_grounding_llm_model_id == null || (trimspace(coalesce(var.bedrock_grounding_llm_model_id, " ")) != "" && !can(regex("\\s", coalesce(var.bedrock_grounding_llm_model_id, " "))))
    error_message = "bedrock_grounding_llm_model_id must be null or a model id without whitespace."
  }
}

variable "bedrock_rule_model_id" {
  description = "NL -> rule drafting model, BEDROCK_RULE_MODEL_ID (deploy config `bedrockRuleModelId`). Null: the CDK default inside the US, the chat model elsewhere (effectiveRuleModelId)."
  type        = string
  # Null means DEFAULT_BEDROCK_RULE_MODEL_ID (libs/ts-shared/src/constants.ts) inside the US.
  default = null

  validation {
    condition     = var.bedrock_rule_model_id == null || can(regex("^\\S+$", var.bedrock_rule_model_id))
    error_message = "bedrock_rule_model_id must be null or a model id without whitespace."
  }
}

variable "deny_bedrock" {
  description = "No Bedrock in the account (CDK context `deny_bedrock`): no guardrail grants, parameters, GUARDRAIL_SSM_PARAM, RETRIEVAL_GUARDRAIL_ID or RETRIEVAL_GUARDRAIL_VERSION (bedrockGuardrails false), and every role gets the DenyBedrock aspect's two Deny statements."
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
  description = "System-defined guardrail profile, e.g. `apac.guardrail.v1:0` (CDK context `guardrail_profile`). Set, the task role's ApplyGuardrail grant also names it (guardrailProfileResources)."
  type        = string
  default     = ""

  validation {
    condition     = trimspace(var.guardrail_profile) == "" || can(regex("^[a-z]+(?:-[a-z]+)*\\.guardrail\\.v[0-9]+:[0-9]+$", trimspace(var.guardrail_profile)))
    error_message = "guardrail_profile must be a system-defined guardrail profile id such as \"apac.guardrail.v1:0\", got: ${var.guardrail_profile}"
  }
}

variable "oops_endpoint" {
  description = "OoPS! pitfall scan endpoint, OOPS_ENDPOINT (CDK context `oops_endpoint`). Empty leaves the variable unset and the scan off."
  type        = string
  default     = ""

  # The scan POSTs the whole serialised ontology, so never over plaintext.
  validation {
    condition     = trimspace(var.oops_endpoint) == "" || can(regex("(?i)^https://", trimspace(var.oops_endpoint)))
    error_message = "oops_endpoint must be an https:// URL (got \"${trimspace(var.oops_endpoint)}\"): the OoPS! scan sends the serialised ontology to it."
  }
}

# Pre-built image mode only (CDK context of the same names).

variable "ontology_engine_image_uri" {
  description = "Pre-built ontology-engine image (CDK context `ontology_engine_image_uri`). Only the part after its last `:` is used, as the tag in ecr_repository_name. The task runs on X86_64, so the image must be linux/amd64."
  type        = string

  validation {
    condition     = var.ontology_engine_image_uri != ""
    error_message = "ontology_engine_image_uri must be set: this root models only the pre-built image mode."
  }
}

variable "ecr_repository_arn" {
  description = "ARN of the ECR repository holding the image (CDK context `ecr_repository_arn`). The image URI's account and region come from it."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:ecr:[a-z0-9-]+:[0-9]{12}:repository/.+$", var.ecr_repository_arn))
    error_message = "ecr_repository_arn '${var.ecr_repository_arn}' is not an ECR repository ARN (arn:<partition>:ecr:<region>:<account>:repository/<name>)."
  }
}

variable "ecr_repository_name" {
  description = "Name of the ECR repository holding the image (CDK context `ecr_repository_name`)."
  type        = string

  validation {
    condition     = var.ecr_repository_name != ""
    error_message = "ecr_repository_name must be set: this root models only the pre-built image mode."
  }
}

# The OntologyStackProps the app leaves at their defaults.

variable "ontology_cpu" {
  description = "Fargate CPU units of the task definition (OntologyStackProps.cpu)."
  type        = number
  default     = 8192
}

variable "ontology_memory_mib" {
  description = "Fargate memory in MiB of the task definition (OntologyStackProps.memoryLimitMiB)."
  type        = number
  default     = 32768
}

variable "ontology_container_port" {
  description = "Port the ontology engine listens on (OntologyStackProps.containerPort). The network root's ingress rule on the ECS group and the namespace root's ontology-engine endpoint use 8001."
  type        = number
  default     = 8001
}

variable "ontology_desired_count" {
  description = "Desired task count of the service (OntologyStackProps.desiredCount)."
  type        = number
  default     = 1
}

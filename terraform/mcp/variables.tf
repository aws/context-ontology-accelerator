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
  description = "GRAPH_BASE_URI of the runtime (CDK context `graph_base_uri`, brandEnv in infra/lib/utils/brand-env.ts)."
  type        = string
  # DEFAULT_GRAPH_BASE_URI in libs/ts-shared/src/constants.ts.
  default = "http://coa.amazon.com"
}

variable "event_source_prefix" {
  description = "EVENT_SOURCE_PREFIX of the runtime (CDK context `event_source_prefix`). Empty means resource_prefix, as in resolveContext."
  type        = string
  default     = ""
}

variable "context_manager_image_uri" {
  description = "Pre-built Context Manager image URI, <account>.dkr.ecr.<region>.amazonaws.com/<repo>[:<tag>] (CDK context `context_manager_image_uri`, the image serve runs too). The runtime pulls it as is; the pull grant is on the repository parsed from it."
  type        = string

  # parseEcrImageUri in infra/lib/utils/ecr-utils.ts: a host of at least six dot-separated parts,
  # the 2nd and 3rd `dkr` and `ecr`, and a non-empty repository before the last `:`.
  validation {
    condition     = can(regex("^[^/.]*\\.dkr\\.ecr(\\.[^/.]*){3,}/([^:].*|:.*:.*)$", var.context_manager_image_uri))
    error_message = "context_manager_image_uri must be <account>.dkr.ecr.<region>.amazonaws.com/<repository>[:<tag>], got: ${var.context_manager_image_uri}"
  }
}

variable "mcp_metric_write_tools" {
  description = "CDK context `mcp_metric_write_tools`: registers the MCP metric tools that write or delete (create_metric, update_metric, import_metric_model, delete_segment, delete_metric) by setting MCP_METRIC_WRITE_TOOLS_ENABLED=true on the runtime. Off, the server serves the read tools only."
  type        = bool
  default     = false
}

variable "metric_api_timeout_s" {
  description = "The metric API Lambda's timeout in seconds, as set in the metric-service root (CDK context `metric_api_timeout_s`): the MCP server's read timeout on a direct metric call is this plus 5."
  type        = number
  default     = 150
  nullable    = false

  validation {
    condition     = floor(var.metric_api_timeout_s) == var.metric_api_timeout_s && var.metric_api_timeout_s >= 30 && var.metric_api_timeout_s <= 900
    error_message = "metric_api_timeout_s must be a whole number of seconds from 30 through 900."
  }
}

variable "mcp_cm_invoke_timeout_s" {
  description = "CM_INVOKE_TIMEOUT_S, how long the MCP server waits for Context Manager (CDK context `mcp_cm_invoke_timeout_s`), over serve's resolve_timeout_s."
  type        = number
  default     = 210
  nullable    = false

  validation {
    condition     = floor(var.mcp_cm_invoke_timeout_s) == var.mcp_cm_invoke_timeout_s && var.mcp_cm_invoke_timeout_s >= 10 && var.mcp_cm_invoke_timeout_s <= 900
    error_message = "mcp_cm_invoke_timeout_s must be a whole number of seconds from 10 through 900."
  }
}

variable "deny_bedrock" {
  description = "CDK context `deny_bedrock`: no Bedrock in the account; the runtime role gets the DenyBedrock aspect's two Deny statements."
  type        = bool
  default     = false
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

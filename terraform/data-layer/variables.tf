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
  description = "GRAPH_BASE_URI of the function (CDK context `graph_base_uri`, BrandEnvAspect in infra/lib/utils/brand-env.ts)."
  type        = string
  # DEFAULT_GRAPH_BASE_URI in libs/ts-shared/src/constants.ts.
  default = "http://coa.amazon.com"
}

variable "event_source_prefix" {
  description = "EVENT_SOURCE_PREFIX of the function (CDK context `event_source_prefix`). Empty means resource_prefix, as in resolveContext."
  type        = string
  default     = ""
}


variable "ui_domain" {
  description = "UI custom domain (CDK context `ui_domain`). Set, ALLOWED_ORIGIN is https://<ui_domain>; empty, `*`. The CDK app uses it only when every custom-domain key is set (allowedOrigin in infra/bin/app.ts)."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires a UI custom domain for CORS.
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS: set ui_domain."
  }
}

variable "deny_bedrock" {
  description = "No Bedrock in the account (CDK context `deny_bedrock`): the role gets the DenyBedrock aspect's two Deny statements. The app's embedding-model check is in the sources root."
  type        = bool
  default     = false
}

variable "query_integration_timeout_s" {
  description = "Whole-second metric evaluate and compile integration timeout, shared by the api, data-layer, metric-service and serve roots (the data-layer function's QUERY_INTEGRATION_TIMEOUT_S, and its timeout is this plus one second). Values above 29 require a Regional REST API and an approved integration timeout quota."
  type        = number
  default     = 29
  nullable    = false

  validation {
    condition     = floor(var.query_integration_timeout_s) == var.query_integration_timeout_s && var.query_integration_timeout_s >= 29 && var.query_integration_timeout_s <= 120
    error_message = "query_integration_timeout_s must be a whole number from 29 through 120."
  }
}

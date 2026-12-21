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
  description = "UI custom domain (CDK context `ui_domain`). Set, the functions' ALLOWED_ORIGIN is https://<ui_domain>; empty, `*`. The CDK app uses it only when every custom-domain key is set (allowedOrigin in infra/bin/app.ts)."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires a UI custom domain for CORS.
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS: set ui_domain."
  }
}

variable "smus_admin_principal_arns" {
  description = "IAM role or user ARNs the SMUS admin login role trusts (CDK context `smus_admin_principal_arns`, comma-separated there). Empty means the account's `Admin` role."
  type        = list(string)
  default     = []

  # The iamArnRegex check of namespace-stack.ts; blank entries are dropped, as there.
  validation {
    condition     = alltrue([for a in var.smus_admin_principal_arns : trimspace(a) == "" || can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:(role|user)/[\\w+=,.@/-]+$", trimspace(a)))])
    error_message = "smus_admin_principal_arns contains invalid IAM role/user ARNs: ${join(", ", [for a in var.smus_admin_principal_arns : trimspace(a) if trimspace(a) != "" && !can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:(role|user)/[\\w+=,.@/-]+$", trimspace(a)))])}"
  }
}

variable "smus_require_mfa" {
  description = "Deny assuming the SMUS admin login role without MFA (CDK context `smus_require_mfa`, on only for the string \"true\")."
  type        = bool
  default     = false
}

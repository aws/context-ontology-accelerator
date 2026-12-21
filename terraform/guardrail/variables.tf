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

# resolveGuardrailTier in infra/lib/context.ts: the same defaults and the same synth-time checks.

variable "guardrail_tier" {
  description = "Safeguard tier of both guardrails, `classic` or `standard`, case-insensitive (CDK context `guardrail_tier`). Standard needs `guardrail_profile`."
  type        = string
  default     = "classic"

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
  description = "System-defined guardrail profile for cross-Region inference, e.g. `apac.guardrail.v1:0` (CDK context `guardrail_profile`). Used by the guardrails only on the Standard tier; empty means none."
  type        = string
  default     = ""

  validation {
    condition     = trimspace(var.guardrail_profile) == "" || can(regex("^[a-z]+(?:-[a-z]+)*\\.guardrail\\.v[0-9]+:[0-9]+$", trimspace(var.guardrail_profile)))
    error_message = "guardrail_profile must be a system-defined guardrail profile id such as \"apac.guardrail.v1:0\", got: ${var.guardrail_profile}"
  }
}

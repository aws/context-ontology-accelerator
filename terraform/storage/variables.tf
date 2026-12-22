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

variable "neptune_instance_class" {
  description = "Instance class of the Neptune primary instance (CDK context `neptune_instance_class`)."
  type        = string
  default     = "db.r8g.large"
}

# The OCU checks of storage-stack.ts: min 0, 2, 4, 8, 16 or a multiple of 16 up to 1696; max the
# same but at least 2; min not above max.
variable "aoss_min_ocu" {
  description = "Minimum indexing and search OCUs of the vector-store collection group (CDK context `aoss_min_ocu`). 0 lets indexing scale to zero."
  type        = number
  default     = 2

  validation {
    condition = (floor(var.aoss_min_ocu) == var.aoss_min_ocu && var.aoss_min_ocu >= 0 && var.aoss_min_ocu <= 1696
    && (contains([0, 2, 4, 8, 16], var.aoss_min_ocu) || (var.aoss_min_ocu > 16 && var.aoss_min_ocu % 16 == 0)))
    error_message = "aoss_min_ocu=${var.aoss_min_ocu} is invalid. NEXTGEN min OCU must be 0, 2, 4, 8, 16, or a multiple of 16, up to 1696."
  }
  validation {
    condition     = var.aoss_min_ocu <= var.aoss_max_ocu
    error_message = "aoss_min_ocu (${var.aoss_min_ocu}) cannot exceed aoss_max_ocu (${var.aoss_max_ocu})."
  }
}

variable "aoss_max_ocu" {
  description = "Maximum indexing and search OCUs of the vector-store collection group (CDK context `aoss_max_ocu`)."
  type        = number
  default     = 96

  validation {
    condition = (floor(var.aoss_max_ocu) == var.aoss_max_ocu && var.aoss_max_ocu >= 2 && var.aoss_max_ocu <= 1696
    && (contains([2, 4, 8, 16], var.aoss_max_ocu) || (var.aoss_max_ocu > 16 && var.aoss_max_ocu % 16 == 0)))
    error_message = "aoss_max_ocu=${var.aoss_max_ocu} is invalid. NEXTGEN max OCU must be 2, 4, 8, 16, or a multiple of 16, up to 1696."
  }
}

variable "ui_domain" {
  description = "UI custom domain (CDK context `ui_domain`). Set, the ontology-artifacts bucket allows CORS from https://<ui_domain> only; empty, from any origin. The CDK app uses it only when every custom-domain key is set (infra/bin/app.ts)."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod without a UI custom domain fails rather than
  # allowing presigned PUTs from any origin.
  validation {
    condition     = var.env != "prod" || trimspace(var.ui_domain) != ""
    error_message = "Production deployments require a UI custom domain for CORS. Set ui_domain."
  }
}

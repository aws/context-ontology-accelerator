variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`). In `dev` the stage logs full request and response payloads (dataTraceEnabled)."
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

# The custom-domain context keys of infra/bin/app.ts (CustomDomainConfig): all five or none. As in
# the other roots, ui_domain alone sets the CORS origin.

variable "ui_domain" {
  description = "UI custom domain (CDK context `ui_domain`). Set, the CORS origin of the spec, the gateway responses and the health mock is https://<ui_domain>; empty, `*`."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires a UI custom domain for CORS.
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS: set ui_domain."
  }
}

variable "ui_cert_arn" {
  description = "ACM certificate of the UI domain, in us-east-1 (CDK context `ui_cert_arn`). Only checked here: the web stack uses it."
  type        = string
  default     = ""

  validation {
    # Private mode: ui_cert_arn is the internal ALB's (web root), in the deploy region.
    condition     = var.ui_cert_arn == "" || var.deployment_mode == "private" || try(split(":", var.ui_cert_arn)[3], "") == "us-east-1"
    error_message = "Custom domain: uiCertificateArn must be an ACM certificate in us-east-1 (CloudFront requirement); got region ${try(split(":", var.ui_cert_arn)[3], "")}."
  }
}

variable "api_domain" {
  description = "REST API custom domain (CDK context `api_domain`). With the other four keys, the API is served on a REGIONAL TLS 1.2 custom domain, the execute-api endpoint is disabled and an alias A record is created in hosted_zone_id."
  type        = string
  default     = ""

  # The all-or-none check of infra/bin/app.ts (ui_domain alone stays allowed, see above).
  # Skipped in private mode, where ui_domain and ui_cert_arn are the ALB's and a custom API
  # domain is refused (private.tf).
  validation {
    condition = (
      var.deployment_mode == "private" ||
      alltrue([for v in [var.ui_cert_arn, var.api_domain, var.api_cert_arn, var.hosted_zone_id] : v == ""]) ||
      alltrue([for v in [var.ui_domain, var.ui_cert_arn, var.api_domain, var.api_cert_arn, var.hosted_zone_id] : v != ""])
    )
    error_message = "Custom domain requires ALL of: ui_domain, ui_cert_arn, api_domain, api_cert_arn, hosted_zone_id — or none of them."
  }
}

variable "api_cert_arn" {
  description = "ACM certificate of the API domain, in the API region (CDK context `api_cert_arn`)."
  type        = string
  default     = ""

  validation {
    condition     = var.api_cert_arn == "" || try(split(":", var.api_cert_arn)[3], "") == var.aws_region
    error_message = "Custom domain: apiCertificateArn must be in the API region ${var.aws_region}; got ${try(split(":", var.api_cert_arn)[3], "")}."
  }
}

variable "hosted_zone_id" {
  description = "Route53 hosted zone of the custom domains (CDK context `hosted_zone_id`)."
  type        = string
  default     = ""
}

variable "api_web_acl_id" {
  description = "An existing REGIONAL WAF WebACL ARN to associate with the stage (CDK context `api_web_acl_id`). Empty: the stack creates its own WebACL."
  type        = string
  default     = ""
}

variable "api_gateway_cloudwatch_role" {
  description = "Create the region's account-wide API Gateway CloudWatch logging role and point the account at it (CDK context `api_gateway_cloudwatch_role`). Set false to keep a role that is already configured; stage logging needs one."
  type        = bool
  default     = true
}

variable "playground" {
  description = "CDK context `playground`. Off (and serve off), the data-layer routes stay on the 501 stub (withServe in infra/bin/app.ts)."
  type        = bool
  default     = true
}

variable "serve" {
  description = "CDK context `serve`: with playground off, still deploy the serve and data-layer stacks, so the data-layer routes are wired."
  type        = bool
  default     = false
}

variable "deny_bedrock" {
  description = "No Bedrock in the account (CDK context `deny_bedrock`): every role gets the DenyBedrock aspect's two Deny statements."
  type        = bool
  default     = false
}

variable "query_integration_timeout_s" {
  description = "Whole-second metric evaluate and compile integration timeout, shared by the api, metric-service and serve roots. Values above 29 require a Regional REST API and an approved integration timeout quota."
  type        = number
  default     = 29
  nullable    = false

  validation {
    condition     = floor(var.query_integration_timeout_s) == var.query_integration_timeout_s && var.query_integration_timeout_s >= 29 && var.query_integration_timeout_s <= 120
    error_message = "query_integration_timeout_s must be a whole number from 29 through 120."
  }

  validation {
    condition     = var.query_integration_timeout_s == 29 || upper(var.api_endpoint_type) == "REGIONAL"
    error_message = "A timeout above 29 seconds requires api_endpoint_type=REGIONAL and an approved API Gateway integration timeout quota."
  }
}

variable "api_endpoint_type" {
  description = "REST API endpoint type (EDGE or REGIONAL)."
  type        = string
  default     = "EDGE"
  nullable    = false

  validation {
    condition     = contains(["EDGE", "REGIONAL"], upper(var.api_endpoint_type))
    error_message = "api_endpoint_type must be EDGE or REGIONAL."
  }
}

variable "deployment_mode" {
  description = "How COA is exposed (CDK context `deployment_mode`): public, or private (#1769): a PRIVATE API reachable only through COA's execute-api endpoint. api_endpoint_type is then ignored."
  type        = string
  default     = "public"

  validation {
    condition     = contains(["public", "private"], var.deployment_mode)
    error_message = "deployment_mode must be one of public, private."
  }
  # allowedOrigin in infra/bin/app.ts: https://<ui_domain> in private mode, never "*".
  validation {
    condition     = var.deployment_mode != "private" || var.ui_domain != ""
    error_message = "Private mode requires ui_domain: the customer's private name for COA, e.g. coa.acme.internal."
  }
}

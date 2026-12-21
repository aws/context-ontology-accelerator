variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`). In `dev` the Cognito web client also gets the localhost callback and ALLOW_USER_PASSWORD_AUTH."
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

# The custom-domain context keys of infra/bin/app.ts (CustomDomainConfig): all five or none. The web
# stack uses them only when all five are set, as the CDK does.

variable "ui_domain" {
  description = "UI custom domain (CDK context `ui_domain`). With the other four keys, the distribution serves it with ui_cert_arn, alias A and AAAA records are created in hosted_zone_id, and the Cognito callbacks and API CORS origin use it."
  type        = string
  default     = ""

  # allowedOrigin in infra/bin/app.ts: prod requires the custom domain (all five keys, checked on
  # the distribution).
  validation {
    condition     = var.env != "prod" || var.ui_domain != ""
    error_message = "Production deployments require a UI custom domain for CORS. Set the custom-domain context (ui_domain, ...) or SSM config."
  }
}

variable "ui_cert_arn" {
  description = "ACM certificate of the UI domain, in us-east-1 (CDK context `ui_cert_arn`)."
  type        = string
  default     = ""

  validation {
    condition     = var.ui_cert_arn == "" || var.deployment_mode == "private" || try(split(":", var.ui_cert_arn)[3], "") == "us-east-1"
    error_message = "Custom domain: uiCertificateArn must be an ACM certificate in us-east-1 (CloudFront requirement); got region ${try(split(":", var.ui_cert_arn)[3], "")}."
  }
  # Private mode: the internal ALB uses it, so it lives in the deploy region.
  validation {
    condition     = var.deployment_mode != "private" || try(split(":", var.ui_cert_arn)[3], "") == var.aws_region
    error_message = "Private mode requires ui_cert_arn: an ACM certificate for ui_domain in the deploy region ${var.aws_region} (the internal ALB uses it; CloudFront is not used)."
  }
}

variable "api_domain" {
  description = "REST API custom domain (CDK context `api_domain`). With the other four keys, runtime-config.json's apiEndpoint is https://<api_domain>."
  type        = string
  default     = ""

  # The all-or-none check of infra/bin/app.ts (ui_domain alone stays allowed, as in the api root).
  # Skipped in private mode, where ui_domain and ui_cert_arn are the ALB's.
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
  description = "ACM certificate of the API domain, in the API region (CDK context `api_cert_arn`). Only checked here: the api stack uses it."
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

variable "cloudfront_web_acl_id" {
  description = "An existing CLOUDFRONT-scope WAF WebACL ARN for the distribution (CDK context `cloudfront_web_acl_id`). Empty: the WebACL the edge-waf root publishes at /<resource_prefix>/edge/cloudfront-web-acl-arn in us-east-1."
  type        = string
  default     = ""
}

variable "content_security_policy" {
  description = "Fully custom Content-Security-Policy header value (CDK context `content_security_policy`). Empty: the policy derived from runtime-config.json (buildContentSecurityPolicy)."
  type        = string
  default     = ""
}

variable "edge_auth_version_arn" {
  description = "Versioned ARN of a Lambda@Edge viewer-request authorizer in us-east-1 (CDK context `edge_auth_version_arn`). Set, it gates every behavior and adds the caching-disabled /__auth/* behavior; empty, the distribution is ungated."
  type        = string
  default     = ""
}

variable "playground" {
  description = "CDK context `playground`. On, the serve and mcp stacks exist: runtime-config.json gets serveRuntimeArn and mcpRuntimeArn and the CSP the AgentCore origin. Keep in step with the serve and mcp roots."
  type        = bool
  default     = true
}

variable "serve" {
  description = "CDK context `serve`: with playground off, the serve stack still exists (serveRuntimeArn, no mcpRuntimeArn)."
  type        = bool
  default     = false
}

variable "evaluate_panel" {
  description = "CDK context `evaluate_panel`: writes \"evaluatePanel\": true to runtime-config.json."
  type        = bool
  default     = false
}

variable "deployment_mode" {
  description = "How COA is exposed (CDK context `deployment_mode`): public (CloudFront + S3) or private (#1769): one internal ALB on ui_domain serves the UI, /api/* and /agentcore/*."
  type        = string
  default     = "public"

  validation {
    condition     = contains(["public", "private"], var.deployment_mode)
    error_message = "deployment_mode must be one of public, private."
  }
  validation {
    condition     = var.deployment_mode != "private" || var.ui_domain != ""
    error_message = "Private mode requires ui_domain: the customer's private name for COA, e.g. coa.acme.internal."
  }
}

variable "private_zone_id" {
  description = "Private mode: Route 53 private hosted zone to add an alias for ui_domain to (CDK context `private_zone_id`). Empty: point ui_domain at the alb_dns_name output yourself."
  type        = string
  default     = ""
}

variable "private_waf" {
  description = "Private mode: a REGIONAL WAF on the internal ALB (CDK context `private_waf`, default on)."
  type        = bool
  default     = true
}

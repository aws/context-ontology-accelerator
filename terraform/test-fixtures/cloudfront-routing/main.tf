terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "enable_cloudfront_routing_test" {
  type    = bool
  default = false
  validation {
    condition     = var.enable_cloudfront_routing_test
    error_message = "enable_cloudfront_routing_test must be true."
  }
}

variable "allowed_account_ids" {
  type = set(string)
}

variable "resource_prefix" {
  type = string
  validation {
    condition     = startswith(var.resource_prefix, "scl-integ-")
    error_message = "resource_prefix must start with scl-integ-."
  }
}

data "aws_caller_identity" "current" {}

resource "aws_wafv2_web_acl" "dedicated" {
  provider = aws
  name     = "${var.resource_prefix}-cloudfront-routing"
  scope    = "CLOUDFRONT"

  default_action {
    allow {}
  }

  rule {
    name     = "RateLimitPerIp"
    priority = 1
    action {
      block {}
    }
    statement {
      rate_based_statement {
        aggregate_key_type = "IP"
        limit              = 10
        scope_down_statement {
          byte_match_statement {
            field_to_match {
              uri_path {}
            }
            positional_constraint = "STARTS_WITH"
            search_string         = "/waf-proof/"
            text_transformation {
              priority = 0
              type     = "NONE"
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.resource_prefix}-rate-limit-per-ip"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "${var.resource_prefix}-cloudfront-routing"
    sampled_requests_enabled   = true
  }

  lifecycle {
    precondition {
      condition     = contains(var.allowed_account_ids, data.aws_caller_identity.current.account_id)
      error_message = "The current account is not allowlisted for this fixture."
    }
  }
}

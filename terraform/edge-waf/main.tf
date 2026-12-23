# Edge WAF stack: the hand-maintained Terraform twin of
# infra/lib/stacks/foundation/edge-waf-stack.ts.
#
# infra/bin/app.ts creates the stack only when no `cloudfront_web_acl_id` context brings an
# existing CloudFront WebACL and the deploy account is known (CDK_DEFAULT_ACCOUNT, which a
# credentialed deploy always has); with an existing WebACL, this root is not applied.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"
  waf_name    = "${local.name_prefix}-cloudfront-waf"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "foundation"
  }
}

# WafWebAcl in infra/lib/constructs/waf-web-acl.ts, with scope CLOUDFRONT and namePrefix
# "cloudfront": the AWS Common Rule Set and a per-IP rate limit, default allow.
resource "aws_wafv2_web_acl" "cloudfront" {
  name  = local.waf_name
  scope = "CLOUDFRONT"

  default_action {
    allow {}
  }

  rule {
    name     = "AWS-AWSManagedRulesCommonRuleSet"
    priority = 0

    override_action {
      none {}
    }

    statement {
      managed_rule_group_statement {
        name        = "AWSManagedRulesCommonRuleSet"
        vendor_name = "AWS"
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.waf_name}-common-rule-set"
      sampled_requests_enabled   = true
    }
  }

  # Blocks a source IP above the limit per rolling 5 minutes, before the auth layer runs.
  # EdgeWafStack passes no rateLimit, so the limit is DEFAULT_WAF_RATE_LIMIT_PER_5MIN
  # (infra/lib/constants.ts).
  rule {
    name     = "RateLimitPerIp"
    priority = 1

    action {
      block {}
    }

    statement {
      rate_based_statement {
        aggregate_key_type = "IP"
        limit              = 2000
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.waf_name}-rate-limit-per-ip"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = local.waf_name
    sampled_requests_enabled   = true
  }
}

# The web stack, which can live in another region, reads the ARN from here cross-region
# (cfWebAclParamName in infra/bin/app.ts; the prefix only, no env).
resource "aws_ssm_parameter" "web_acl_arn" {
  name        = "/${var.resource_prefix}/edge/cloudfront-web-acl-arn"
  description = "CLOUDFRONT-scope WAF WebACL ARN for the SCL web distribution"
  type        = "String"
  value       = aws_wafv2_web_acl.cloudfront.arn
}

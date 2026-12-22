# Private front door (deployment_mode = "private", #1769), as PrivateUIConstruct
# (infra/lib/constructs/private-ui-construct.ts): one internal ALB on ui_domain that forwards to
# the VPC endpoints' ENI IPs, with Host and path rewrites:
#   /agentcore/* -> bedrock-agentcore (prefix dropped)
#   /api/*       -> private API stage
#   /*           -> private UI bucket through the S3 interface endpoint (app routes -> /index.html)
# The network root publishes the endpoints and the ALB security group. Nothing here exists in
# public mode.

locals {
  # PRIVATE_ALB_IDLE_TIMEOUT_S: above AgentCore's longest SSE gap (design §6).
  alb_idle_timeout_s = 900
  alb_log_prefix     = "alb"

  # Keyed as the target groups; priority as PRIVATE_RULE_PRIORITY.
  front_door_routes = local.private_mode ? {
    agentcore = {
      vpce     = "bedrock-agentcore"
      priority = 10
      path     = "/agentcore/*"
      host     = "bedrock-agentcore.${var.aws_region}.amazonaws.com"
      regex    = "^/agentcore(/.*)$"
      replace  = "$1"
    }
    api = {
      vpce     = "execute-api"
      priority = 20
      path     = "/api/*"
      host     = "${local.rest_api_id}.execute-api.${var.aws_region}.amazonaws.com"
      regex    = "^/api/(.*)$"
      replace  = "/${local.stage_name}/$1"
    }
    web = {
      vpce     = "s3"
      priority = 30
      path     = "/*"
      host     = "${aws_s3_bucket.ui.bucket}.s3.${var.aws_region}.amazonaws.com"
      regex    = "^.*$"
      replace  = "/index.html"
    }
  } : {}

  # One target per endpoint ENI.
  front_door_targets = merge([for k, r in local.front_door_routes : {
    for eni in split(",", data.aws_ssm_parameter.front_door["vpce/${r.vpce}/eni-ids"].insecure_value) : "${k}/${eni}" => { route = k, eni = eni }
  }]...)

  ui_read_via_vpce_statement = local.private_mode ? {
    Sid       = "ReadViaCoaS3Endpoint"
    Effect    = "Allow"
    Principal = { AWS = "*" }
    Action    = "s3:GetObject"
    Resource  = "${aws_s3_bucket.ui.arn}/*"
    Condition = { StringEquals = { "aws:SourceVpce" = data.aws_ssm_parameter.front_door["vpce/s3"].insecure_value } }
  } : null

  # The region-agnostic log-delivery principal (logAccessLogs' replacement in the CDK).
  alb_log_delivery_statement = local.private_mode ? {
    Sid       = "AlbAccessLogDelivery"
    Effect    = "Allow"
    Principal = { Service = "logdelivery.elasticloadbalancing.amazonaws.com" }
    Action    = "s3:PutObject"
    Resource  = "${aws_s3_bucket.access_logs["alb"].arn}/${local.alb_log_prefix}/AWSLogs/${local.account_id}/*"
    Condition = { ArnLike = { "aws:SourceArn" = "arn:${local.partition}:elasticloadbalancing:${var.aws_region}:${local.account_id}:loadbalancer/*" } }
  } : null
}

data "aws_ssm_parameter" "front_door" {
  for_each = toset(local.private_mode ? [
    "front-door-alb-security-group-id", "private-subnet-ids", "vpc-id", "vpce/s3",
    "vpce/bedrock-agentcore/eni-ids", "vpce/execute-api/eni-ids", "vpce/s3/eni-ids",
  ] : [])
  name = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_network_interface" "front_door" {
  for_each = local.front_door_targets
  id       = each.value.eni
}

resource "aws_lb" "front_door" {
  count = local.private_mode ? 1 : 0

  name_prefix                = "coa-"
  internal                   = true
  load_balancer_type         = "application"
  subnets                    = split(",", data.aws_ssm_parameter.front_door["private-subnet-ids"].insecure_value)
  security_groups            = [data.aws_ssm_parameter.front_door["front-door-alb-security-group-id"].insecure_value]
  idle_timeout               = local.alb_idle_timeout_s
  drop_invalid_header_fields = true

  access_logs {
    enabled = true
    bucket  = aws_s3_bucket.access_logs["alb"].id
    prefix  = local.alb_log_prefix
  }

  depends_on = [aws_s3_bucket_policy.access_logs]
}

resource "aws_lb_listener" "front_door" {
  count = local.private_mode ? 1 : 0

  load_balancer_arn = aws_lb.front_door[0].arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-Res-2021-06"
  certificate_arn   = var.ui_cert_arn

  # The security headers CloudFront adds in public mode. ALB caps each value at 1 KB.
  routing_http_response_strict_transport_security_header_value = "max-age=63072000; includeSubDomains; preload"
  routing_http_response_x_content_type_options_header_value    = "nosniff"
  routing_http_response_x_frame_options_header_value           = "DENY"
  routing_http_response_content_security_policy_header_value   = local.content_security_policy

  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Not found"
      status_code  = "404"
    }
  }

  lifecycle {
    precondition {
      condition     = length(local.content_security_policy) <= 1024
      error_message = "The Content-Security-Policy is ${length(local.content_security_policy)} bytes; the private ALB allows at most 1024."
    }
  }
}

resource "aws_lb_target_group" "front_door" {
  for_each = local.front_door_routes

  name_prefix = "coa-"
  vpc_id      = data.aws_ssm_parameter.front_door["vpc-id"].insecure_value
  target_type = "ip"
  protocol    = "HTTPS"
  port        = 443

  # The endpoints answer "/" with 4xx (no Host match); any answer below 500 means the ENI is up.
  health_check {
    protocol = "HTTPS"
    path     = "/"
    matcher  = "200-499"
  }
}

resource "aws_lb_target_group_attachment" "front_door" {
  for_each = local.front_door_targets

  target_group_arn = aws_lb_target_group.front_door[each.value.route].arn
  target_id        = data.aws_network_interface.front_door[each.key].private_ip
  port             = 443
}

resource "aws_lb_listener_rule" "front_door" {
  for_each = local.front_door_routes

  listener_arn = aws_lb_listener.front_door[0].arn
  priority     = each.value.priority

  condition {
    path_pattern {
      values = [each.value.path]
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.front_door[each.key].arn
  }

  transform {
    type = "host-header-rewrite"
    host_header_rewrite_config {
      rewrite {
        regex   = ".*"
        replace = each.value.host
      }
    }
  }

  transform {
    type = "url-rewrite"
    url_rewrite_config {
      rewrite {
        regex   = each.value.regex
        replace = each.value.replace
      }
    }
  }
}

# Static files go to the UI bucket as they are, before the SPA fallback (priority 30), which
# gives every other path index.html, as CloudFront's 403/404 fallback does in public mode: an app
# route can contain a dot. PRIVATE_WEB_ASSET_PATHS in private-ui-construct.ts (ALB: at most 5).
locals {
  web_asset_paths = ["/assets/*", "/downloads/*", "/*.svg", "/runtime-config*.json"]
}

resource "aws_lb_listener_rule" "front_door_assets" {
  count = local.private_mode ? 1 : 0

  listener_arn = aws_lb_listener.front_door[0].arn
  priority     = 25

  condition {
    path_pattern {
      values = local.web_asset_paths
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.front_door["web"].arn
  }

  transform {
    type = "host-header-rewrite"
    host_header_rewrite_config {
      rewrite {
        regex   = ".*"
        replace = local.front_door_routes.web.host
      }
    }
  }
}

# ── REGIONAL WAF on the ALB (WafWebAcl, scope REGIONAL) ──
# The API's own WAF behind this one handles query-string size, with an exception for DataZone
# pagination tokens on /tables, and body size for /api, so SizeRestrictions_QUERYSTRING and
# SizeRestrictions_BODY are excluded here: AgentCore query and MCP bodies can exceed 8 KB.
locals {
  alb_waf_name = "${local.name_prefix}-alb-waf"
}

resource "aws_wafv2_web_acl" "alb" {
  count = local.private_mode && var.private_waf ? 1 : 0

  name  = local.alb_waf_name
  scope = "REGIONAL"
  rule_json = jsonencode([
    {
      Name           = "AWS-AWSManagedRulesCommonRuleSet"
      Priority       = 0
      OverrideAction = { None = {} }
      Statement = {
        ManagedRuleGroupStatement = { ExcludedRules = [{ Name = "SizeRestrictions_QUERYSTRING" }, { Name = "SizeRestrictions_BODY" }], Name = "AWSManagedRulesCommonRuleSet", VendorName = "AWS" }
      }
      VisibilityConfig = { CloudWatchMetricsEnabled = true, MetricName = "${local.alb_waf_name}-common-rule-set", SampledRequestsEnabled = true }
    },
    {
      Name             = "RateLimitPerIp"
      Priority         = 1
      Action           = { Block = {} }
      Statement        = { RateBasedStatement = { AggregateKeyType = "IP", Limit = 2000 } }
      VisibilityConfig = { CloudWatchMetricsEnabled = true, MetricName = "${local.alb_waf_name}-rate-limit-per-ip", SampledRequestsEnabled = true }
    },
  ])

  default_action {
    allow {}
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = local.alb_waf_name
    sampled_requests_enabled   = true
  }
}

resource "aws_wafv2_web_acl_association" "alb" {
  count = local.private_mode && var.private_waf ? 1 : 0

  resource_arn = aws_lb.front_door[0].arn
  web_acl_arn  = aws_wafv2_web_acl.alb[0].arn
}

# WAF requires the aws-waf-logs- name prefix for CloudWatch Logs delivery.
resource "aws_cloudwatch_log_group" "alb_waf" {
  count = local.private_mode && var.private_waf ? 1 : 0

  name              = "aws-waf-logs-${local.name_prefix}-alb"
  retention_in_days = 30
}

resource "aws_wafv2_web_acl_logging_configuration" "alb" {
  count = local.private_mode && var.private_waf ? 1 : 0

  resource_arn            = aws_wafv2_web_acl.alb[0].arn
  log_destination_configs = [aws_cloudwatch_log_group.alb_waf[0].arn]

  # Never log the bearer token.
  redacted_fields {
    single_header {
      name = "authorization"
    }
  }
}

# ── DNS ──
resource "aws_route53_record" "front_door" {
  count = local.private_mode && var.private_zone_id != "" ? 1 : 0

  zone_id = var.private_zone_id
  name    = "${var.ui_domain}."
  type    = "A"

  alias {
    name                   = aws_lb.front_door[0].dns_name
    zone_id                = aws_lb.front_door[0].zone_id
    evaluate_target_health = false
  }
}

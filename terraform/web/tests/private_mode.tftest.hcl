# deployment_mode = "private" (#1769): an internal ALB replaces CloudFront.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "x" }
  }
  mock_data "aws_network_interface" {
    defaults = { private_ip = "10.0.1.10" }
  }
}
mock_provider "aws" {
  alias = "us_east_1"
}

override_data {
  target = data.aws_ssm_parameter.auth["idp-type"]
  values = { insecure_value = "COGNITO" }
}
override_data {
  target = data.aws_ssm_parameter.auth["federated-provider-names"]
  values = { insecure_value = "[]" }
}
override_data {
  target = data.aws_ssm_parameter.cdk["issuer"]
  values = { insecure_value = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_abc" }
}
override_data {
  target = data.aws_ssm_parameter.api["url"]
  values = { insecure_value = "https://abc123.execute-api.us-east-1.amazonaws.com/prod/" }
}
override_data {
  target = data.aws_ssm_parameter.api["rest-api-id"]
  values = { insecure_value = "abc123" }
}
override_data {
  target = data.aws_ssm_parameter.api["stage-name"]
  values = { insecure_value = "prod" }
}
override_data {
  target = data.aws_ssm_parameter.cognito["cognito-domain-prefix"]
  values = { insecure_value = "demo-dev-auth" }
}

variables {
  resource_prefix = "demo"
  env             = "dev"
  aws_region      = "us-east-1"
  playground      = false
}

run "public_mode_keeps_cloudfront" {
  command = plan
  plan_options {
    target = [aws_cloudfront_distribution.web, aws_lb.front_door]
  }
  assert {
    condition     = length(aws_cloudfront_distribution.web) == 1 && length(aws_lb.front_door) == 0
    error_message = "Public mode serves through CloudFront and has no ALB."
  }
}

run "private_mode_front_door" {
  command = plan
  variables {
    deployment_mode = "private"
    ui_domain       = "coa.corp.example.com"
    ui_cert_arn     = "arn:aws:acm:us-east-1:123456789012:certificate/abcd"
  }
  override_data {
    target = data.aws_ssm_parameter.front_door["vpce/bedrock-agentcore/eni-ids"]
    values = { insecure_value = "eni-a1,eni-a2" }
  }
  override_data {
    target = data.aws_ssm_parameter.front_door["vpce/execute-api/eni-ids"]
    values = { insecure_value = "eni-b1,eni-b2" }
  }
  override_data {
    target = data.aws_ssm_parameter.front_door["vpce/s3/eni-ids"]
    values = { insecure_value = "eni-c1,eni-c2" }
  }
  override_data {
    target = data.aws_ssm_parameter.front_door["private-subnet-ids"]
    values = { insecure_value = "subnet-1,subnet-2" }
  }
  plan_options {
    target = [
      aws_cloudfront_distribution.web, aws_lb_listener_rule.front_door, aws_lb_listener_rule.front_door_assets, aws_lb_target_group_attachment.front_door,
      aws_wafv2_web_acl_association.alb, aws_wafv2_web_acl_logging_configuration.alb, aws_s3_bucket_policy.ui,
    ]
  }
  assert {
    condition     = length(aws_cloudfront_distribution.web) == 0
    error_message = "Private mode has no CloudFront distribution."
  }
  assert {
    condition     = aws_lb.front_door[0].internal && aws_lb.front_door[0].idle_timeout == 900 && aws_lb.front_door[0].drop_invalid_header_fields
    error_message = "The ALB is internal, idle timeout 900 s, invalid headers dropped."
  }
  assert {
    condition     = aws_lb_listener.front_door[0].ssl_policy == "ELBSecurityPolicy-TLS13-1-2-Res-2021-06" && aws_lb_listener.front_door[0].routing_http_response_x_frame_options_header_value == "DENY"
    error_message = "HTTPS listener with the TLS 1.3 policy and security headers."
  }
  assert {
    condition     = !strcontains(aws_lb_listener.front_door[0].routing_http_response_content_security_policy_header_value, "execute-api")
    error_message = "The private CSP allows the API through 'self'."
  }
  assert {
    condition     = { for k, r in aws_lb_listener_rule.front_door : k => r.priority } == { agentcore = 10, api = 20, web = 30 }
    error_message = "Rule priorities: /agentcore 10, /api 20, web 30."
  }
  assert {
    condition     = [for t in aws_lb_listener_rule.front_door["api"].transform : one(t.url_rewrite_config[0].rewrite).replace if t.type == "url-rewrite"] == ["/prod/$1"]
    error_message = "/api/x is rewritten to the stage."
  }
  assert {
    condition     = [for t in aws_lb_listener_rule.front_door["api"].transform : one(t.host_header_rewrite_config[0].rewrite).replace if t.type == "host-header-rewrite"] == ["abc123.execute-api.us-east-1.amazonaws.com"]
    error_message = "The API rule rewrites Host to the private API."
  }
  assert {
    condition     = [for t in aws_lb_listener_rule.front_door["web"].transform : one(t.url_rewrite_config[0].rewrite).regex if t.type == "url-rewrite"] == ["^.*$"]
    error_message = "Every app route, dotted ones too, gets index.html (as CloudFront's 403/404 fallback)."
  }
  assert {
    condition     = aws_lb_listener_rule.front_door_assets[0].priority == 25 && toset(one(one(aws_lb_listener_rule.front_door_assets[0].condition).path_pattern).values) == toset(["/assets/*", "/downloads/*", "/*.svg", "/runtime-config*.json"])
    error_message = "Static files go to the bucket as they are, before the SPA fallback."
  }
  assert {
    condition     = length([for t in aws_lb_listener_rule.front_door_assets[0].transform : t if t.type == "url-rewrite"]) == 0
    error_message = "The asset rule rewrites only the Host, never the path."
  }
  assert {
    condition     = length(aws_lb_target_group_attachment.front_door) == 6
    error_message = "Each endpoint ENI is a target (3 endpoints x 2 AZs)."
  }
  assert {
    condition     = length(aws_wafv2_web_acl_association.alb) == 1 && length(aws_wafv2_web_acl_logging_configuration.alb) == 1
    error_message = "A REGIONAL WAF guards the ALB and logs with Authorization redacted."
  }
  assert {
    condition = (
      aws_wafv2_web_acl.alb[0].scope == "REGIONAL" &&
      jsondecode(aws_wafv2_web_acl.alb[0].rule_json)[0].Statement.ManagedRuleGroupStatement.ExcludedRules == [{ Name = "SizeRestrictions_QUERYSTRING" }, { Name = "SizeRestrictions_BODY" }] &&
      jsondecode(aws_wafv2_web_acl.alb[0].rule_json)[1].Statement.RateBasedStatement.AggregateKeyType == "IP"
    )
    error_message = "The ALB WAF is REGIONAL, skips the size rules the API WAF covers, and limits each source IP."
  }
  assert {
    condition     = local.ui_read_via_vpce_statement.Condition.StringEquals["aws:SourceVpce"] == "x"
    error_message = "The UI bucket is read only through COA's S3 endpoint."
  }
  assert {
    condition     = local.ui_read_via_vpce_statement.Sid == "ReadViaCoaS3Endpoint" && local.ui_read_via_vpce_statement.Principal.AWS == "*"
    error_message = "The UI bucket is read through COA's S3 endpoint, not CloudFront."
  }
}

run "private_mode_needs_regional_certificate" {
  command = plan
  variables {
    deployment_mode = "private"
    ui_domain       = "coa.corp.example.com"
    ui_cert_arn     = "arn:aws:acm:us-west-2:123456789012:certificate/abcd"
  }
  plan_options {
    target = [aws_lb_listener.front_door]
  }
  expect_failures = [var.ui_cert_arn]
}

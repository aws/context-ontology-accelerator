# deployment_mode = "private" (#1769): a PRIVATE API locked to COA's execute-api endpoint.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "vpce-0123456789abcdef0" }
  }
  # Valid ARNs for what the private_api apply creates on the way.
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_lambda_function" {
    defaults = {
      arn        = "arn:aws:lambda:us-west-2:123456789012:function:mock"
      invoke_arn = "arn:aws:apigateway:us-west-2:lambda:path/2015-03-31/functions/arn:aws:lambda:us-west-2:123456789012:function:mock/invocations"
    }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-west-2:123456789012:log-group:mock" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:us-west-2:123456789012:mock" }
  }
  mock_resource "aws_api_gateway_stage" {
    defaults = { arn = "arn:aws:apigateway:us-west-2::/restapis/abc123/stages/prod" }
  }
  mock_resource "aws_wafv2_web_acl" {
    defaults = { arn = "arn:aws:wafv2:us-west-2:123456789012:regional/webacl/mock/abc" }
  }
}
mock_provider "archive" {}

variables {
  resource_prefix = "demo"
  env             = "dev"
  aws_region      = "us-east-1"
}

run "public_mode_unchanged" {
  command = plan
  plan_options {
    target = [aws_api_gateway_rest_api.this, aws_api_gateway_stage.this, aws_wafv2_web_acl.api]
  }
  assert {
    condition     = strcontains(aws_wafv2_web_acl.api[0].rule_json, "\"Name\":\"RateLimitPerIp\"") && strcontains(aws_wafv2_web_acl.api[0].rule_json, "\"AggregateKeyType\":\"IP\"")
    error_message = "Public mode keeps the per-IP rate rule."
  }
  assert {
    condition     = local.private_api_policy == null
    error_message = "Public mode has no resource policy."
  }
  assert {
    condition     = !strcontains(one(aws_api_gateway_stage.this.access_log_settings).format, "vpceId")
    error_message = "Public mode keeps the access-log format."
  }
  assert {
    condition     = length(local.redeployment_inputs) == 2 && local.redeployment_inputs[1] == local.gateway_response_parameters
    error_message = "Public mode keeps main's redeployment inputs (body and gateway responses only), so the same hash."
  }
}

# An apply (mocked), so the API's id and execution ARN are known and the policy can be checked.
run "private_api" {
  command = apply
  variables {
    deployment_mode = "private"
    aws_region      = "us-west-2"
    ui_domain       = "coa.corp.example.com"
    # The internal ALB's certificate, in the deploy region (not us-east-1).
    ui_cert_arn = "arn:aws:acm:us-west-2:123456789012:certificate/abcd"
  }
  override_resource {
    target = aws_api_gateway_rest_api.this
    values = { id = "abc123", execution_arn = "arn:aws:execute-api:us-west-2:123456789012:abc123" }
  }
  plan_options {
    target = [aws_api_gateway_rest_api.this, aws_api_gateway_rest_api_policy.private, aws_api_gateway_stage.this, aws_wafv2_web_acl.api]
  }
  assert {
    condition     = one(one(aws_api_gateway_rest_api.this.endpoint_configuration).types) == "PRIVATE"
    error_message = "Private mode makes the API PRIVATE."
  }
  assert {
    condition     = one(aws_api_gateway_rest_api.this.endpoint_configuration).vpc_endpoint_ids == toset(["vpce-0123456789abcdef0"])
    error_message = "The API is bound to COA's execute-api endpoint."
  }
  assert {
    condition     = [for s in local.private_api_policy.Statement : s.Effect] == ["Allow", "Deny"] && aws_api_gateway_rest_api_policy.private[0].policy == jsonencode(local.private_api_policy)
    error_message = "The resource policy allows COA's endpoint and denies every other source."
  }
  assert {
    condition = (
      local.private_api_policy.Statement[0].Condition.StringEquals["aws:SourceVpce"] == "vpce-0123456789abcdef0" &&
      local.private_api_policy.Statement[1].Condition.StringNotEquals["aws:SourceVpce"] == "vpce-0123456789abcdef0"
    )
    error_message = "Allow and Deny both name COA's execute-api endpoint."
  }
  assert {
    condition     = alltrue([for st in local.private_api_policy.Statement : st.Resource == "arn:aws:execute-api:us-west-2:123456789012:abc123/*"])
    error_message = "The policy names the API by its full ARN, as API Gateway stores it, so a re-plan is empty."
  }
  assert {
    condition     = length(local.redeployment_inputs) == 4 && local.redeployment_inputs[2] == jsonencode(local.private_api_policy) && local.redeployment_inputs[3] == "vpce-0123456789abcdef0"
    error_message = "Private mode redeploys when the resource policy or the bound endpoint changes."
  }
  assert {
    condition     = strcontains(one(aws_api_gateway_stage.this.access_log_settings).format, "$context.identity.vpceId")
    error_message = "Private mode logs the source VPC endpoint."
  }
  assert {
    condition     = !strcontains(aws_wafv2_web_acl.api[0].rule_json, "RateLimitPerIp")
    error_message = "Behind the ALB the API WAF has no per-IP rule; the ALB WAF limits each real source IP."
  }
}

run "private_mode_requires_ui_domain" {
  command = plan
  variables {
    deployment_mode = "private"
  }
  plan_options {
    target = [aws_api_gateway_rest_api.this]
  }
  expect_failures = [var.deployment_mode]
}

run "public_mode_still_needs_us_east_1_certificate" {
  command = plan
  variables {
    ui_domain      = "coa.example.com"
    ui_cert_arn    = "arn:aws:acm:us-west-2:123456789012:certificate/abcd"
    api_domain     = "api.coa.example.com"
    api_cert_arn   = "arn:aws:acm:us-east-1:123456789012:certificate/efgh"
    hosted_zone_id = "Z0123456789ABCDEFGHIJ"
  }
  plan_options {
    target = [aws_api_gateway_rest_api.this]
  }
  expect_failures = [var.ui_cert_arn]
}

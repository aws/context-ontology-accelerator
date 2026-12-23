# Private deployment mode (#1769), as api-stack.ts privateApi: a PRIVATE endpoint bound to COA's
# execute-api interface endpoint, a resource policy that refuses every other source, and the
# 403 / JWKS alarms. Nothing here exists in public mode.

locals {
  private_mode = var.deployment_mode == "private"
  # insecure_value: an endpoint id is not secret, and the policy diff is what a reviewer reads.
  private_vpce_id = local.private_mode ? data.aws_ssm_parameter.private_vpce[0].insecure_value : null

  # Full ARNs, as API Gateway stores the policy: the short "execute-api:/*" reads back as
  # arn:...:execute-api:<region>:<account>:<api-id>/*, so a policy written with it plans a change,
  # and a redeployment (the trigger hashes the policy), on every run. The ARN names the API, so the
  # policy is its own resource (aws_api_gateway_rest_api_policy below), not the API's policy argument.
  private_api_policy = local.private_mode ? {
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowCoaVpce"
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = "execute-api:Invoke"
        Resource  = "${aws_api_gateway_rest_api.this.execution_arn}/*"
        Condition = { StringEquals = { "aws:SourceVpce" = local.private_vpce_id } }
      },
      {
        Sid       = "DenyOtherVpce"
        Effect    = "Deny"
        Principal = { AWS = "*" }
        Action    = "execute-api:Invoke"
        Resource  = "${aws_api_gateway_rest_api.this.execution_arn}/*"
        Condition = { StringNotEquals = { "aws:SourceVpce" = local.private_vpce_id } }
      },
    ]
  } : null
}

resource "aws_api_gateway_rest_api_policy" "private" {
  count = local.private_mode ? 1 : 0

  rest_api_id = aws_api_gateway_rest_api.this.id
  policy      = jsonencode(local.private_api_policy)
}

data "aws_ssm_parameter" "private_vpce" {
  count = local.private_mode ? 1 : 0
  name  = "/${var.resource_prefix}/${var.env}/network/vpce/execute-api"
}

resource "aws_cloudwatch_log_metric_filter" "private_api_403" {
  count = local.private_mode ? 1 : 0

  name           = "${local.name_prefix}-private-api-403"
  log_group_name = aws_cloudwatch_log_group.access_logs.name
  pattern        = "{ $.status = \"403\" }"

  metric_transformation {
    name      = "Api403"
    namespace = "COA/PrivateFrontDoor"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "private_api_403" {
  count = local.private_mode ? 1 : 0

  alarm_name          = "${local.name_prefix}-private-api-403"
  alarm_description   = "The private API answered 403. An empty vpceId in ApiAccessLogs means the resource policy refused a caller that did not come through COA's execute-api endpoint."
  namespace           = "COA/PrivateFrontDoor"
  metric_name         = "Api403"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 10
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

# The filter below needs the group to exist before the authorizer first logs, so Terraform owns it
# in private mode. Lambda creates the group itself on its first call and nothing deletes it, so an
# environment that ran in public mode (switched in place, or destroyed and redeployed with the same
# prefix and env) still has it: the import below adopts that group instead of failing with
# ResourceAlreadyExistsException. The CDK reads authorizerFn.logGroup, whose Custom::LogRetention
# creates the group when it is missing, accepts one that exists and leaves it on delete;
# skip_destroy leaves it too, on a destroy and on a switch back to public mode.
locals {
  private_authorizer_log_group = "/aws/lambda/${local.authorizer_name}"
  # The prefix search also returns longer names; keep the exact one.
  private_authorizer_log_group_leftover = toset([
    for n in try(data.aws_cloudwatch_log_groups.private_authorizer_leftover[0].log_group_names, []) :
    n if n == local.private_authorizer_log_group
  ])
}

data "aws_cloudwatch_log_groups" "private_authorizer_leftover" {
  count = local.private_mode ? 1 : 0

  log_group_name_prefix = local.private_authorizer_log_group
}

import {
  for_each = local.private_authorizer_log_group_leftover
  to       = aws_cloudwatch_log_group.private_authorizer[0]
  id       = each.value
}

resource "aws_cloudwatch_log_group" "private_authorizer" {
  count = local.private_mode ? 1 : 0

  name         = "/aws/lambda/${aws_lambda_function.authorizer.function_name}"
  skip_destroy = true
}

resource "aws_cloudwatch_log_metric_filter" "private_jwks_fetch_failed" {
  count = local.private_mode ? 1 : 0

  name           = "${local.name_prefix}-private-jwks-fetch-failed"
  log_group_name = aws_cloudwatch_log_group.private_authorizer[0].name
  pattern        = "\"Failed to fetch JWKS\""

  metric_transformation {
    name      = "JwksFetchFailed"
    namespace = "COA/PrivateFrontDoor"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "private_jwks_fetch_failed" {
  count = local.private_mode ? 1 : 0

  alarm_name          = "${local.name_prefix}-private-authorizer-jwks-fetch-failed"
  alarm_description   = "The API authorizer could not fetch the IdP's JWKS (IdP down or no outbound route). Every API call answers 401 once the cached keys expire."
  namespace           = "COA/PrivateFrontDoor"
  metric_name         = "JwksFetchFailed"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}

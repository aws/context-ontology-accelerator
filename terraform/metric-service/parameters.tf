# The SSM parameters the CDK stack writes. api-fn-arn is at its CDK name (`${ssmPrefix}/metric/...`,
# no env segment); no root reads it, as the api, mcp and namespace roots name the function
# (`<prefix>-<env>-metric-api`) and the stack passes nothing else to later stacks (no CloudFormation
# export), so there is no Terraform-only parameter.

resource "aws_ssm_parameter" "api_fn_arn" {
  name  = "${local.ssm_prefix}/metric/api-fn-arn"
  type  = "String"
  value = aws_lambda_function.fn["MetricApiFn"].arn
}

# Env-scoped: without the playground the metric API role is the query consumer the sources pipeline
# grants on Glue sources (publishQueryConsumerRole); with it, the serve root writes this name.
resource "aws_ssm_parameter" "query_consumer_role_arn" {
  count = var.playground ? 0 : 1

  name  = "${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
  type  = "String"
  value = aws_iam_role.fn["MetricApiFn"].arn
}

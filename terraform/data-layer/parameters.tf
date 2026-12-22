# The SSM parameter the CDK stack writes (`${ssmPrefix}/data-layer/...`, no env segment). No root
# reads it, as the api root names the function (`<prefix>-<env>-data-layer-api`), and the stack
# passes nothing else to later stacks (no CloudFormation export), so there is no Terraform-only
# parameter.

resource "aws_ssm_parameter" "api_fn_arn" {
  name  = "${local.ssm_prefix}/data-layer/api-fn-arn"
  type  = "String"
  value = aws_lambda_function.api.arn
}

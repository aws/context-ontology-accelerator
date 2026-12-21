# The SSM parameters the CDK stack writes (`${ssmPrefix}/...`, no env segment); the mcp, web and
# data-layer stacks read them.

resource "aws_ssm_parameter" "cdk" {
  for_each = {
    "serve/aoss-proxy-lambda-arn" = { value = aws_lambda_function.aoss_proxy.arn, description = "AOSS search proxy Lambda ARN (shared with MCP stack)" }
    "serve/runtime-arn"           = { value = aws_bedrockagentcore_agent_runtime.context_manager.agent_runtime_arn, description = "AgentCore Runtime ARN for the Context Manager" }
  }

  name        = "${local.ssm_prefix}/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

# Env-scoped, unlike the other two: a sibling environment's deploy must not overwrite the query
# consumer role that connector stacks grant (publishQueryConsumerRole, the playground only).
resource "aws_ssm_parameter" "runtime_role_arn" {
  count = var.playground ? 1 : 0

  name        = "${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
  description = "AgentCore Runtime IAM role ARN (consumer query principal)"
  type        = "String"
  value       = aws_iam_role.runtime.arn
}

# Terraform-only: published for other Terraform roots; CDK passes this as a CloudFormation export
# (the web stack's serveRuntimeArn in infra/bin/app.ts).
resource "aws_ssm_parameter" "export" {
  for_each = {
    "runtime-arn" = { value = aws_bedrockagentcore_agent_runtime.context_manager.agent_runtime_arn, description = "AgentCore Runtime ARN for the Context Manager" }
  }

  name        = "/${var.resource_prefix}/${var.env}/serve/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

# The SSM parameters the CDK stack writes (`${ssmPrefix}/...`, no env segment). The web stack reads
# mcp/runtime-arn for the console's MCP page, as does the mcp-proxy client. No other stack takes a
# prop or export from this one, so there is no Terraform-only parameter.

resource "aws_ssm_parameter" "cdk" {
  for_each = {
    "mcp/runtime-arn"      = { value = aws_bedrockagentcore_agent_runtime.mcp.agent_runtime_arn, description = "AgentCore Runtime ARN for the MCP Server" }
    "mcp/runtime-role-arn" = { value = aws_iam_role.runtime.arn, description = "MCP Runtime IAM role ARN" }
  }

  name        = "${local.ssm_prefix}/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

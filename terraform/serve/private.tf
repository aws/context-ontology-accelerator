# Private deployment mode (#1769), as infra/lib/utils/agentcore-policy.ts: the runtime and its
# DEFAULT endpoint accept the invoke actions (InvokeAgentRuntime*) only through COA's
# bedrock-agentcore endpoint, with an explicit Deny for every other source. Nothing here exists in public mode.

locals {
  private_mode = var.deployment_mode == "private"
  # CDK construct ids: AgentCoreRuntimeVpceOnlyPolicy, AgentCoreRuntimeEndpointVpceOnlyPolicy.
  vpce_only_targets = local.private_mode ? {
    runtime  = aws_bedrockagentcore_agent_runtime.context_manager.agent_runtime_arn
    endpoint = "${aws_bedrockagentcore_agent_runtime.context_manager.agent_runtime_arn}/runtime-endpoint/DEFAULT"
  } : {}

  # insecure_value: an endpoint id is not secret, and the policy diff is what a reviewer reads.
  agentcore_vpce_id = local.private_mode ? data.aws_ssm_parameter.agentcore_vpce[0].insecure_value : null

  # The statements without their Resource (the runtime ARN is only known after apply).
  vpce_only_statements = [
    {
      Sid       = "AllowViaCoaVpce"
      Effect    = "Allow"
      Principal = "*"
      Action    = "bedrock-agentcore:InvokeAgentRuntime*"
      Condition = { StringEquals = { "aws:SourceVpce" = local.agentcore_vpce_id } }
    },
    {
      Sid       = "DenyOutsideCoaVpce"
      Effect    = "Deny"
      Principal = "*"
      Action    = "bedrock-agentcore:InvokeAgentRuntime*"
      Condition = { StringNotEquals = { "aws:SourceVpce" = local.agentcore_vpce_id } }
    },
  ]

  # One policy document per target ARN.
  vpce_only_policy = { for k, arn in local.vpce_only_targets : k => jsonencode({
    Version   = "2012-10-17"
    Statement = [for st in local.vpce_only_statements : merge(st, { Resource = arn })]
  }) }
}

data "aws_ssm_parameter" "agentcore_vpce" {
  count = local.private_mode ? 1 : 0
  name  = "/${var.resource_prefix}/${var.env}/network/vpce/bedrock-agentcore"
}

resource "aws_bedrockagentcore_resource_policy" "vpce_only_runtime" {
  count = local.private_mode ? 1 : 0

  resource_arn = local.vpce_only_targets.runtime
  policy       = local.vpce_only_policy.runtime
}

# After the runtime policy, as the CDK orders them.
resource "aws_bedrockagentcore_resource_policy" "vpce_only_endpoint" {
  count = local.private_mode ? 1 : 0

  resource_arn = local.vpce_only_targets.endpoint
  policy       = local.vpce_only_policy.endpoint

  depends_on = [aws_bedrockagentcore_resource_policy.vpce_only_runtime]
}

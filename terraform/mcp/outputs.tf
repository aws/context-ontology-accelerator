# The stack's three CfnOutputs.

output "mcp_runtime_arn" {
  description = "MCP AgentCore Runtime ARN"
  value       = aws_bedrockagentcore_agent_runtime.mcp.agent_runtime_arn
}

output "mcp_runtime_id" {
  description = "MCP AgentCore Runtime ID"
  value       = aws_bedrockagentcore_agent_runtime.mcp.agent_runtime_id
}

output "mcp_runtime_name" {
  description = "MCP AgentCore Runtime name"
  value       = local.runtime_name
}

# The stack's three CfnOutputs; the runtime ARN is also the one value another stack imports.

output "agent_runtime_arn" {
  description = "AgentCore Runtime ARN"
  value       = aws_bedrockagentcore_agent_runtime.context_manager.agent_runtime_arn
}

output "agent_runtime_id" {
  description = "AgentCore Runtime ID"
  value       = aws_bedrockagentcore_agent_runtime.context_manager.agent_runtime_id
}

output "agent_runtime_name" {
  description = "AgentCore Runtime name for the Context Manager"
  value       = local.runtime_name
}

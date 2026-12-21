# The stack's two CfnOutputs. No stack imports a value from it: consumers read the SSM parameters.

output "guardrail_id" {
  value = awscc_bedrock_guardrail.primary.guardrail_id
}

output "retrieval_guardrail_id" {
  value = awscc_bedrock_guardrail.retrieval.guardrail_id
}

# The stack's two CfnOutputs (no export: later stacks read the SSM parameters in parameters.tf).

output "ontology_service_endpoint" {
  description = "Ontology Engine internal endpoint via Cloud Map DNS"
  value       = local.endpoint
}

output "ontology_table_name" {
  description = "Ontology Engine DynamoDB table name"
  value       = aws_dynamodb_table.ontology_engine.name
}

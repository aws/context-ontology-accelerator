# The stack's CfnOutputs (null where the idp type does not create them), plus the values app.ts
# passes to other stacks as props. No stack imports a CloudFormation export from it: consumers
# read the SSM parameters.

output "idp_type" {
  value = var.idp_type
}

output "user_pool_id" {
  value = local.cognito ? aws_cognito_user_pool.this[0].id : null
}

output "user_pool_client_id" {
  value = local.cognito ? aws_cognito_user_pool_client.web[0].id : null
}

output "mcp_client_id" {
  description = "Cognito client ID for MCP/CLI (PKCE, localhost redirect)"
  value       = local.cognito ? aws_cognito_user_pool_client.mcp[0].id : null
}

output "cognito_domain_url" {
  description = "Cognito Hosted UI domain URL"
  value       = local.cognito ? "https://${aws_cognito_user_pool_domain.this[0].domain}.auth.${var.aws_region}.amazoncognito.com" : null
}

# The OIDC branch's `Issuer` output.
output "issuer" {
  value = local.issuer
}

# authnz's claims_mappings variable.
output "initial_claims_mappings" {
  value = local.initial_claims_mappings
}

output "federated_provider_names" {
  value = local.federated_provider_names
}

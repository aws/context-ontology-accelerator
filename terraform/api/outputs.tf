# The stack's CfnOutputs (ApiEndpoint, and the SpecRestApi's own RestApiEndpoint, the same URL).

locals {
  # RestApi.url: https://<id>.execute-api.<region>.<url suffix>/<stage>/
  api_url = "https://${aws_api_gateway_rest_api.this.id}.execute-api.${var.aws_region}.${data.aws_partition.current.dns_suffix}/${aws_api_gateway_stage.this.stage_name}/"
}

output "api_endpoint" {
  description = "REST API endpoint URL"
  value       = local.api_url
}

output "rest_api_id" {
  description = "REST API ID"
  value       = aws_api_gateway_rest_api.this.id
}

output "stage_name" {
  description = "REST API deployment stage name"
  value       = aws_api_gateway_stage.this.stage_name
}

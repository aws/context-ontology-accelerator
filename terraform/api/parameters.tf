# Terraform-only: what later stacks take from this one. The CDK stack writes no SSM parameter; the
# web stack takes the API's URL, id and stage name as props (apiEndpoint, apiRestApiId and
# apiStageName in infra/bin/app.ts, CloudFormation exports of the RestApi and its stage), so they
# are published here for a web root. The metric-service and data-layer stacks depend on this one
# for ordering only (the authorizer must serve before their handlers rely on it) and take nothing.

resource "aws_ssm_parameter" "export" {
  for_each = {
    "rest-api-id" = { value = aws_api_gateway_rest_api.this.id, description = "REST API ID" }
    "stage-name"  = { value = aws_api_gateway_stage.this.stage_name, description = "REST API deployment stage name" }
    "url"         = { value = local.api_url, description = "REST API execute-api URL of the stage" }
    # Changes whenever the definition does; the web root re-applies its CORS patch on a change.
    "deployment-id" = { value = aws_api_gateway_deployment.this.id, description = "REST API deployment ID" }
  }

  name        = "/${var.resource_prefix}/${var.env}/api/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

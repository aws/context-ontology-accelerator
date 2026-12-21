# The SSM parameters the CDK stack writes (`${ssmPrefix}/ontology-engine/...`, no env segment). The
# api and data-layer stacks read api-fn-arn; the stack passes nothing else to later stacks (no
# CloudFormation export), so there is no Terraform-only parameter.

resource "aws_ssm_parameter" "cdk" {
  for_each = {
    "cluster-arn"  = { value = aws_ecs_cluster.ontology.arn, description = null }
    "service-name" = { value = aws_ecs_service.ontology.name, description = null }
    # Republished from the network stack, whose export the deployed CDK stack still imports.
    "service-namespace-arn" = { value = local.service_namespace_arn, description = "Cloud Map private DNS namespace ARN (consumed by ontology services)" }
    "endpoint"              = { value = local.endpoint, description = null }
    "dynamodb-table"        = { value = aws_dynamodb_table.ontology_engine.name, description = null }
    "api-fn-arn"            = { value = aws_lambda_function.api_proxy.arn, description = null }
  }

  name        = "${local.ssm_prefix}/ontology-engine/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

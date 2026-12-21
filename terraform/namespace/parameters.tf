# The SSM parameters the CDK stack writes (`${ssmPrefix}/...`, no env segment).

resource "aws_ssm_parameter" "cdk" {
  for_each = {
    "smus/dz-project-access-role-arn"     = { value = aws_iam_role.dz_project_access.arn, description = "New shared DataZone project access role ARN" }
    "smus/domain-id"                      = { value = local.domain_id, description = "SageMaker Unified Studio domain ID" }
    "namespace/namespaces-table-name"     = { value = aws_dynamodb_table.namespaces.name, description = "Namespaces DynamoDB table name" }
    "smus/login-role-arn"                 = { value = aws_iam_role.login.arn, description = "SMUS admin login role ARN" }
    "namespace/api-fn-arn"                = { value = aws_lambda_function.namespace_api.arn, description = "Namespace API Lambda ARN" }
    "namespace/roles-api-fn-arn"          = { value = aws_lambda_function.python["RolesApiFn"].arn, description = "Roles API Lambda ARN" }
    "namespace/platform-roles-api-fn-arn" = { value = aws_lambda_function.python["PlatformRolesApiFn"].arn, description = "Platform Roles API Lambda ARN" }
    "namespace/grants-api-fn-arn"         = { value = aws_lambda_function.python["GrantsApiFn"].arn, description = "Grants API Lambda ARN" }
  }

  name        = "${local.ssm_prefix}/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

# Terraform-only: published for other Terraform roots; CDK passes this as a CloudFormation export
# (the ontology stack's smusDomainId in infra/bin/app.ts).
resource "aws_ssm_parameter" "export" {
  for_each = {
    "domain-id" = { value = local.domain_id, description = "SageMaker Unified Studio domain ID" }
  }

  name        = "/${var.resource_prefix}/${var.env}/namespace/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

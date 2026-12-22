# The SSM parameters the CDK stack writes, at their CDK names (`${ssmPrefix}/...`, no env segment,
# except the connector role ARN). The metric-service, ontology and API stacks read them; nothing
# else this stack exports is imported by another stack, so there is no Terraform-only parameter.

resource "aws_ssm_parameter" "cdk" {
  for_each = {
    # Read by the LakeFormationAdmin handler (federation.tf).
    "sources/federation-provisioner-role-arn" = { value = aws_iam_role.federation_provisioner.arn, description = "Role that must be a Lake Formation data-lake admin to provision federated catalogs" }
    "sources/api-fn-arn"                      = { value = aws_lambda_function.sources_api.arn, description = "Sources API Lambda ARN" }
    "sources/sources-table-name"              = { value = aws_dynamodb_table.sources.name, description = "Sources DynamoDB table name" }
    "sources/source-scan-jobs-table-name"     = { value = aws_dynamodb_table.source_scan_jobs.name, description = "Source scan jobs DynamoDB table name" }
    "sources/doc-ingestion-queue-url"         = { value = aws_sqs_queue.work["doc-ingestion"].url, description = "Sources document ingestion SQS queue URL" }
    "sources/db-scan-queue-url"               = { value = aws_sqs_queue.work["db-scan"].url, description = "Sources database scan SQS queue URL" }
    "sources/db-scan-state-machine-arn"       = { value = aws_sfn_state_machine.db_scan.arn, description = "Sources database scan Step Functions state machine ARN" }
    "sources/doc-ingestion-state-machine-arn" = { value = aws_sfn_state_machine.doc_ingestion.arn, description = "Sources document ingestion Step Functions state machine ARN" }
    "sources/api-role-arn"                    = { value = aws_iam_role.sources_api.arn, description = "Sources API Lambda execution role ARN — the registration-time principal a datasource-access role must trust" }
    # Env-scoped: environments share an account, and a connector stack deployed from a separate
    # CDK app turns this value into a resource policy.
    "${var.env}/sources/db-connector-role-arn" = { value = aws_iam_role.db_connector.arn, description = "Sources database connector Lambda execution role ARN" }
    "sources/db-enrichment-role-arn"           = { value = aws_iam_role.db_enrichment_task.arn, description = "Sources database enrichment ECS task role ARN" }
    "sources/doc-preprocessing-role-arn"       = { value = aws_iam_role.preprocessing_task.arn, description = "Sources document preprocessing ECS task role ARN" }
  }

  name        = "${local.ssm_prefix}/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

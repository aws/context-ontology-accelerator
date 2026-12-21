# The SSM parameters the CDK stack writes (`${ssmPrefix}/...`, ssmPrefix = "/{prefix}" from
# resolveContext in infra/lib/context.ts: no env segment).

resource "aws_ssm_parameter" "athena_results_bucket" {
  name        = "/${var.resource_prefix}/query/athena-results-bucket"
  description = "Athena query results S3 bucket name"
  type        = "String"
  value       = aws_s3_bucket.data["athena-results"].bucket
}

resource "aws_ssm_parameter" "athena_spill_bucket" {
  name        = "/${var.resource_prefix}/query/athena-spill-bucket"
  description = "Athena federated connector spill S3 bucket name"
  type        = "String"
  value       = aws_s3_bucket.data["athena-spill"].bucket
}

resource "aws_ssm_parameter" "opensearch_endpoint" {
  name        = "/${var.resource_prefix}/opensearch/endpoint"
  description = "OpenSearch Serverless collection endpoint"
  type        = "String"
  value       = awscc_opensearchserverless_collection.vector_store.collection_endpoint
}

resource "aws_ssm_parameter" "opensearch_collection_name" {
  name        = "/${var.resource_prefix}/opensearch/collection-name"
  description = "OpenSearch Serverless collection name"
  type        = "String"
  value       = awscc_opensearchserverless_collection.vector_store.name
}

resource "aws_ssm_parameter" "opensearch_collection_arn" {
  name        = "/${var.resource_prefix}/opensearch/collection-arn"
  description = "OpenSearch Serverless collection ARN"
  type        = "String"
  value       = awscc_opensearchserverless_collection.vector_store.arn
}

# Terraform-only: published for other Terraform roots; CDK passes this as a CloudFormation export.
# One parameter per storage export the other stacks import that the parameters above do not
# already carry (the Athena bucket names are in /{prefix}/query/).
resource "aws_ssm_parameter" "export" {
  for_each = {
    "neptune-cluster-endpoint"       = { value = awscc_neptune_db_cluster.neptune.endpoint, description = "Neptune cluster writer endpoint" }
    "neptune-cluster-resource-id"    = { value = awscc_neptune_db_cluster.neptune.cluster_resource_id, description = "Neptune cluster resource ID (IAM data-access ARNs)" }
    "neptune-cluster-id"             = { value = awscc_neptune_db_cluster.neptune.db_cluster_identifier, description = "Neptune cluster identifier" }
    "athena-results-bucket-arn"      = { value = aws_s3_bucket.data["athena-results"].arn, description = "Athena query results S3 bucket ARN" }
    "athena-spill-bucket-arn"        = { value = aws_s3_bucket.data["athena-spill"].arn, description = "Athena federated connector spill S3 bucket ARN" }
    "ontology-artifacts-bucket-name" = { value = aws_s3_bucket.data["ontology-artifacts"].bucket, description = "Ontology artifacts S3 bucket name" }
    "ontology-artifacts-bucket-arn"  = { value = aws_s3_bucket.data["ontology-artifacts"].arn, description = "Ontology artifacts S3 bucket ARN" }
  }

  name        = "/${var.resource_prefix}/${var.env}/storage/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

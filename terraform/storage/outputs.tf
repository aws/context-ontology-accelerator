# The stack's CfnOutputs. Other roots read the cross-stack values from SSM (parameters.tf).

output "neptune_cluster_endpoint" {
  description = "Neptune cluster writer endpoint"
  value       = awscc_neptune_db_cluster.neptune.endpoint
}

output "neptune_port" {
  description = "Neptune port"
  value       = awscc_neptune_db_cluster.neptune.port
}

output "opensearch_endpoint" {
  description = "OpenSearch Serverless collection endpoint"
  value       = awscc_opensearchserverless_collection.vector_store.collection_endpoint
}

output "opensearch_collection_name" {
  description = "OpenSearch Serverless collection name"
  value       = awscc_opensearchserverless_collection.vector_store.name
}

output "athena_results_bucket" {
  description = "Athena query results bucket"
  value       = aws_s3_bucket.data["athena-results"].bucket
}

output "athena_spill_bucket" {
  description = "Athena federated connector spill bucket"
  value       = aws_s3_bucket.data["athena-spill"].bucket
}

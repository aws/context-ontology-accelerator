# The stack's six CfnOutputs (no export: other stacks read the SSM parameters in parameters.tf).

output "sources_table_name" {
  value = aws_dynamodb_table.sources.name
}

output "source_scan_jobs_table_name" {
  value = aws_dynamodb_table.source_scan_jobs.name
}

output "sources_api_fn_arn" {
  value = aws_lambda_function.sources_api.arn
}

output "sources_data_bucket_name" {
  value = aws_s3_bucket.data.bucket
}

output "sources_doc_ingestion_state_machine_arn" {
  value = aws_sfn_state_machine.doc_ingestion.arn
}

output "sources_db_scan_state_machine_arn" {
  value = aws_sfn_state_machine.db_scan.arn
}

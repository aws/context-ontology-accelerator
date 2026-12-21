# The graph-source verify pipeline: the verify function that probes a registered SPARQL source
# and moves it to APPROVED or SCAN_FAILED (its queue pair is in queues.tf, its alarms and
# dashboard rows in monitoring.tf), and the GraphClusterClaimReleaseFailed metric and alarm.

locals {
  # graphSourceNeptuneClusterArns in infra/lib/utils/graph-source-clusters.ts.
  graph_probed_cluster_arns = [for id in var.graph_source_neptune_clusters : "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${trimspace(id)}/*" if trimspace(id) != ""]
}

resource "aws_iam_role" "graph_verify" {
  name_prefix        = substr("${local.stack_name}-GraphVerifyFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "graph_verify" {
  name = "GraphVerifyFnServiceRoleDefaultPolicyD7D1452D"
  role = aws_iam_role.graph_verify.id
  policy = jsonencode({
    Statement = concat([
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.scan_jobs_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.scan_jobs_table_arns
      },
      # GetEngineStatus is the whole probe, on each cluster graph_source_neptune_clusters names.
      ], length(local.graph_probed_cluster_arns) > 0 ? [
      {
        Action   = "neptune-db:GetEngineStatus"
        Effect   = "Allow"
        Resource = local.graph_probed_cluster_arns
        Sid      = "GraphVerifyNeptuneEngineStatus"
      },
      ] : [], [
      # The verify probes only an endpoint of a cluster this account lists in its region.
      {
        Action = ["rds:DescribeDBClusterEndpoints", "rds:DescribeDBClusters"]
        Effect = "Allow"
        Resource = [
          "arn:${local.partition}:rds:${var.aws_region}:${local.account_id}:cluster:*",
          "arn:${local.partition}:rds:${var.aws_region}:${local.account_id}:cluster-endpoint:*",
        ]
        Sid = "GraphVerifyListAccountNeptuneClusters"
      },
      {
        Action   = local.sqs_consume
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["graph-verify"].arn
      },
    ])
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "graph_verify" {
  function_name    = "${local.name_prefix}-sources-graph-verify"
  role             = aws_iam_role.graph_verify.arn
  runtime          = "python3.12"
  handler          = "coa_sources.database.graph_verify.handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/GraphVerifyFn.zip"
  source_code_hash = lookup(local.zip_hash, "GraphVerifyFn", null)
  timeout          = 30
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "GraphVerifyFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group, local.sparql_source_egress_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE          = aws_dynamodb_table.sources.name
      SOURCE_SCAN_JOBS_TABLE = aws_dynamodb_table.source_scan_jobs.name
      # The platform catalog cluster, which the verify always refuses: the storage stack's fixed
      # dbClusterIdentifier, a name rather than an import.
      PLATFORM_NEPTUNE_CLUSTER_ID = "${local.name_prefix}-neptune"
      GRAPH_VERIFY_MAX_RECEIVES   = "3"
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.graph_verify, aws_iam_role_policy_attachment.lambda]
}

# A cluster claim whose release failed locks the cluster for every other namespace and nothing
# reaps it, so the verify's and the delete path's release failures are counted from their logs, as
# one metric. The CDK reaches each function's log group through fn.logGroup, a Custom::LogRetention
# that creates the group if it is missing, sets no retention and leaves the group on delete;
# skip_destroy keeps it the same way. A group Lambda already created (the sources API's, the delete
# worker's) must be imported before the first apply.
locals {
  claim_release_functions = {
    GraphVerify        = aws_lambda_function.graph_verify.function_name
    SourcesApi         = aws_lambda_function.sources_api.function_name
    SourceDeleteWorker = aws_lambda_function.source_delete_worker.function_name
  }
}

resource "aws_cloudwatch_log_group" "claim_release" {
  for_each     = local.claim_release_functions
  name         = "/aws/lambda/${each.value}"
  skip_destroy = true
}

resource "aws_cloudwatch_log_metric_filter" "claim_release" {
  for_each       = aws_cloudwatch_log_group.claim_release
  name           = "${local.stack_name}-${each.key}ClaimReleaseFailedFilter"
  log_group_name = each.value.name
  pattern        = "{ $.event = \"graph_cluster_claim_release_failed\" }"

  metric_transformation {
    namespace = local.sources_metric_namespace
    name      = "GraphClusterClaimReleaseFailed"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "claim_release" {
  alarm_name          = "${local.name_prefix}-graph-cluster-claim-release-failed"
  alarm_description   = "A Neptune cluster claim could not be released after a failed verify or a source delete, so the cluster stays registered to that namespace. Search the graph-verify, sources-api and sources-delete-worker logs for graph_cluster_claim_release_failed and delete the GRAPHCLUSTER# claim row if no source uses it."
  namespace           = local.sources_metric_namespace
  metric_name         = "GraphClusterClaimReleaseFailed"
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# These were counted resources; carry existing state over to the single instances.
moved {
  from = aws_iam_role.graph_verify[0]
  to   = aws_iam_role.graph_verify
}

moved {
  from = aws_iam_role_policy.graph_verify[0]
  to   = aws_iam_role_policy.graph_verify
}

moved {
  from = aws_lambda_function.graph_verify[0]
  to   = aws_lambda_function.graph_verify
}

moved {
  from = aws_cloudwatch_metric_alarm.claim_release[0]
  to   = aws_cloudwatch_metric_alarm.claim_release
}

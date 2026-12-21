# The stack's SQS queues: SQS-managed encryption and a TLS-only queue policy (enforceSSL) on every
# queue; each work queue redrives to its DLQ, and its worker function reads it through an event
# source mapping. The graph-verify function is in graph.tf.

locals {
  # DLQs keep messages 14 days. Keys name the queue: <prefix>-<env>-sources-<key>-dlq.
  dlqs = ["db-connector", "db-scan", "bulk-review", "delete", "doc-run-cleanup-reaper", "doc-ingestion", "glue-event", "graph-verify"]

  # The visibility timeout is above the worker's timeout, so a message stays invisible until the
  # worker has succeeded or failed. Keys name the queue: <prefix>-<env>-sources-<key>-queue.
  work_queues = merge(
    {
      "db-scan"     = { visibility_timeout = 90, max_receive_count = 3 }
      "bulk-review" = { visibility_timeout = 360, max_receive_count = 3 }
      "delete"      = { visibility_timeout = 960, max_receive_count = 3 }
      # Every receive counts, including one the Lambda poller never hands to the trigger, and each
      # such miss hides the message for the whole timeout: 6x the trigger's 30s, and room for
      # several misses. A redelivery cannot start a second execution (it is named after the run).
      "doc-ingestion" = { visibility_timeout = 180, max_receive_count = 10 }
      "glue-event"    = { visibility_timeout = 180, max_receive_count = 5 }
      "graph-verify"  = { visibility_timeout = 90, max_receive_count = 3 }
    },
  )

  # The worker of each work queue (SqsEventSource): batch 1 and at most 5 concurrent invocations,
  # except the Glue event rescan, which reports partial batch failures of up to 10 messages.
  queue_consumers = merge(
    {
      "db-scan"       = { function_name = aws_lambda_function.db_scan_trigger.function_name, batch_size = 1, partial_failures = false }
      "bulk-review"   = { function_name = aws_lambda_function.bulk_review_worker.function_name, batch_size = 1, partial_failures = false }
      "delete"        = { function_name = aws_lambda_function.source_delete_worker.function_name, batch_size = 1, partial_failures = true }
      "doc-ingestion" = { function_name = aws_lambda_function.doc_ingestion_trigger.function_name, batch_size = 1, partial_failures = false }
      "glue-event"    = { function_name = aws_lambda_function.glue_event_rescan.function_name, batch_size = 10, partial_failures = true }
      "graph-verify"  = { function_name = aws_lambda_function.graph_verify.function_name, batch_size = 1, partial_failures = false }
    },
  )

  queue_tls_only = {
    Action    = "sqs:*"
    Condition = { Bool = { "aws:SecureTransport" = "false" } }
    Effect    = "Deny"
    Principal = { AWS = "*" }
  }
}

# max_message_size: the CDK leaves MaximumMessageSize unset, so SQS applies its default of 1 MiB;
# the aws provider sends its own default of 262144 (256 KiB) unless the size is set.
resource "aws_sqs_queue" "dlq" {
  for_each                  = toset(local.dlqs)
  name                      = "${local.stack_name}-${each.key}-dlq"
  message_retention_seconds = 1209600
  max_message_size          = 1048576
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "work" {
  for_each                   = local.work_queues
  name                       = "${local.stack_name}-${each.key}-queue"
  visibility_timeout_seconds = each.value.visibility_timeout
  max_message_size           = 1048576
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq[each.key].arn
    maxReceiveCount     = each.value.max_receive_count
  })
}

resource "aws_sqs_queue_policy" "dlq" {
  for_each  = aws_sqs_queue.dlq
  queue_url = each.value.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [merge(local.queue_tls_only, { Resource = each.value.arn })],
      # The run-cleanup reaper rule's target DLQ (DocRunCleanupReaperRule in pipelines.tf).
      each.key == "doc-run-cleanup-reaper" ? [{
        Action    = "sqs:SendMessage"
        Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.doc_run_cleanup_reaper.arn } }
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Resource  = each.value.arn
        # The CDK's statement id: the rule's unique id (local.stack_id, monitoring.tf).
        Sid = "AllowEventRule${local.stack_id}DocRunCleanupReaperRule${upper(substr(md5("${local.stack_name}/DocRunCleanupReaperRule"), 0, 8))}"
      }] : [],
    )
  })
}

resource "aws_sqs_queue_policy" "work" {
  for_each  = aws_sqs_queue.work
  queue_url = each.value.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [merge(local.queue_tls_only, { Resource = each.value.arn })],
      # The per-source Glue rescan rules the sources API creates at runtime send here.
      each.key == "glue-event" ? [{
        Action = "sqs:SendMessage"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.account_id }
          ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/${local.name_prefix}-glue-rescan-*" }
        }
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Resource  = each.value.arn
        Sid       = "AllowEventBridgeSend"
      }] : [],
    )
  })
}

resource "aws_lambda_event_source_mapping" "work" {
  for_each                = local.queue_consumers
  event_source_arn        = aws_sqs_queue.work[each.key].arn
  function_name           = each.value.function_name
  batch_size              = each.value.batch_size
  function_response_types = each.value.partial_failures ? ["ReportBatchItemFailures"] : null

  scaling_config {
    maximum_concurrency = 5
  }
}

# The reapers' failure queue: a terminal scan or ingestion event the scan reaper did not handle,
# either from Lambda after its retries (the function's on-failure destination) or from
# EventBridge when it could not invoke it (the two reaper rules' target DLQ).
resource "aws_sqs_queue" "reaper_failures" {
  name                      = "${local.stack_name}-reaper-failures"
  message_retention_seconds = 1209600
  max_message_size          = 1048576
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "reaper_failures" {
  queue_url = aws_sqs_queue.reaper_failures.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [merge(local.queue_tls_only, { Resource = aws_sqs_queue.reaper_failures.arn })],
      [for id, rule in { DbScanReaperRule = aws_cloudwatch_event_rule.db_scan_reaper, DocIngestionReaperRule = aws_cloudwatch_event_rule.doc_ingestion_reaper } : {
        Action                            = "sqs:SendMessage"
        Condition                         = { ArnEquals = { "aws:SourceArn" = rule.arn } }
        Effect                            = "Allow"
        Principal                         = { Service = "events.amazonaws.com" }
        Resource                          = aws_sqs_queue.reaper_failures.arn
        # The CDK's statement id: the rule's unique id (local.stack_id, monitoring.tf).
        Sid = "AllowEventRule${local.stack_id}${id}${upper(substr(md5("${local.stack_name}/${id}"), 0, 8))}"
      }],
    )
  })
}

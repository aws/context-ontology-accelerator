# The document pipeline's functions: the document deletion cleanup, the run cleanup of a stopped
# run, the ingestion trigger and its dead-letter recovery. Preprocessing, the ingestion's first step, is an ECS task (ecs.tf).

# Document deletion cleanup: drops a deleted document source's graph and index data (the deletion
# state machine).

resource "aws_iam_role" "doc_deletion_cleanup" {
  name_prefix        = substr("${local.stack_name}-SourcesDocDeletionCleanupFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "doc_deletion_cleanup" {
  name = "SourcesDocDeletionCleanupFnServiceRoleDefaultPolicy5DC9809C"
  role = aws_iam_role.doc_deletion_cleanup.id
  policy = jsonencode({
    Statement = [
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      { Action = "s3:DeleteObject*", Effect = "Allow", Resource = "${aws_s3_bucket.data.arn}/*" },
      {
        Action   = ["s3:GetObject*", "s3:GetBucket*", "s3:List*"]
        Effect   = "Allow"
        Resource = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "doc_deletion_cleanup" {
  function_name    = "${local.name_prefix}-sources-doc-deletion-cleanup"
  role             = aws_iam_role.doc_deletion_cleanup.arn
  runtime          = "python3.12"
  handler          = "cleanup_handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/SourcesDocDeletionCleanupFn.zip"
  source_code_hash = lookup(local.zip_hash, "SourcesDocDeletionCleanupFn", null)
  timeout          = 300
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "SourcesDocDeletionCleanupFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({ DOC_SOURCES_TABLE = aws_dynamodb_table.sources.name }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.doc_deletion_cleanup, aws_iam_role_policy_attachment.lambda]
}

# Run cleanup: removes a stopped run's rows and staging (the run cleanup state machine), and
# records STOP_FAILED for an execution that timed out or aborted (DocRunCleanupReaperRule).

resource "aws_iam_role" "doc_run_cleanup" {
  name_prefix        = substr("${local.stack_name}-SourcesDocRunCleanupFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "doc_run_cleanup" {
  name = "SourcesDocRunCleanupFnServiceRoleDefaultPolicyB270A5D7"
  role = aws_iam_role.doc_run_cleanup.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "sqs:SendMessage"
        Effect   = "Allow"
        Resource = aws_sqs_queue.dlq["doc-run-cleanup-reaper"].arn
      },
      {
        Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
        Effect   = "Allow"
        Resource = aws_dynamodb_table.sources.arn
      },
      {
        Action    = ["s3:ListBucket", "s3:ListBucketVersions"]
        Condition = { StringLike = { "s3:prefix" = ["????????-????-????-????-????????????/staging/*"] } }
        Effect    = "Allow"
        Resource  = aws_s3_bucket.data.arn
      },
      {
        Action   = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Effect   = "Allow"
        Resource = "${aws_s3_bucket.data.arn}/????????-????-????-????-????????????/staging/*/????????-????-????-????-????????????/*"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "doc_run_cleanup" {
  function_name    = "${local.name_prefix}-sources-doc-run-cleanup"
  role             = aws_iam_role.doc_run_cleanup.arn
  runtime          = "python3.12"
  handler          = "coa_sources.documents.run_cleanup.handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/SourcesDocRunCleanupFn.zip"
  source_code_hash = lookup(local.zip_hash, "SourcesDocRunCleanupFn", null)
  timeout          = 300
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "SourcesDocRunCleanupFn")
      error_message = local.zip_missing
    }
  }

  dead_letter_config {
    target_arn = aws_sqs_queue.dlq["doc-run-cleanup-reaper"].arn
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({ SOURCES_TABLE = aws_dynamodb_table.sources.name }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.doc_run_cleanup, aws_iam_role_policy_attachment.lambda]
}

# Ingestion trigger: starts the ingestion state machine for each message on the ingestion queue,
# at most doc_ingestion_max_concurrency at once (an admission semaphore on the sources table).

resource "aws_iam_role" "doc_ingestion_trigger" {
  name_prefix        = substr("${local.stack_name}-SourcesDocIngestionTriggerFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "doc_ingestion_trigger" {
  name = "SourcesDocIngestionTriggerFnServiceRoleDefaultPolicyE98FEC5E"
  role = aws_iam_role.doc_ingestion_trigger.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "states:StartExecution"
        Effect   = "Allow"
        Resource = aws_sfn_state_machine.doc_ingestion.arn
      },
      {
        Action   = "dynamodb:GetItem"
        Effect   = "Allow"
        Resource = local.namespaces_table_arn
        Sid      = "ReadNamespaceLanguage"
      },
      # The run fence: the source items only (the namespace partitions), not the indexes.
      {
        Action    = "dynamodb:UpdateItem"
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["NS#*"] } }
        Effect    = "Allow"
        Resource  = aws_dynamodb_table.sources.arn
        Sid       = "IngestionRunSourceItems"
      },
      {
        Action   = "states:StopExecution"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:states:${var.aws_region}:${local.account_id}:execution:${aws_sfn_state_machine.doc_ingestion.name}:*"
      },
      {
        Action   = "states:DescribeExecution"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:states:${var.aws_region}:${local.account_id}:execution:${aws_sfn_state_machine.doc_ingestion.name}:*"
      },
      # Only the admission semaphore item (DOC_INGESTION_SEMAPHORE_PK), never the source rows.
      {
        Action    = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["SYSTEM#DOC_INGESTION"] } }
        Effect    = "Allow"
        Resource  = aws_dynamodb_table.sources.arn
        Sid       = "DocIngestionAdmissionSemaphore"
      },
      # A deferred message is re-sent to the queue while the admission slots are full.
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.work["doc-ingestion"].arn },
      {
        Action   = local.sqs_consume
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["doc-ingestion"].arn
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "doc_ingestion_trigger" {
  function_name    = "${local.name_prefix}-sources-doc-ingestion-trigger"
  role             = aws_iam_role.doc_ingestion_trigger.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/SourcesDocIngestionTriggerFn.zip"
  source_code_hash = lookup(local.zip_hash, "SourcesDocIngestionTriggerFn", null)
  timeout          = 30
  memory_size      = 128

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "SourcesDocIngestionTriggerFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      STATE_MACHINE_ARN     = aws_sfn_state_machine.doc_ingestion.arn
      SOURCES_TABLE         = aws_dynamodb_table.sources.name
      INGESTION_QUEUE_URL   = aws_sqs_queue.work["doc-ingestion"].url
      MAX_ACTIVE_EXECUTIONS = tostring(var.doc_ingestion_max_concurrency)
      # A deferred message is re-sent fresh, so a deferral does not count toward maxReceiveCount
      # (a poller miss still does).
      ADMISSION_RETRY_DELAY_SECONDS = "60"
      BEDROCK_MODEL_ARN             = local.chat_model_arn
      NAMESPACES_TABLE              = local.namespaces_table_name
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.doc_ingestion_trigger, aws_iam_role_policy_attachment.lambda]
}

# The function's log group, for the slot reconciliation filter (monitoring.tf). The CDK makes it
# with a Custom::LogRetention that sets no retention and keeps the group on delete.
resource "aws_cloudwatch_log_group" "doc_ingestion_trigger" {
  name         = "/aws/lambda/${local.name_prefix}-sources-doc-ingestion-trigger"
  skip_destroy = true
}

# Ingestion dead-letter recovery: redrives each message on the ingestion DLQ once, then fails its
# never-admitted source (REGISTERED, no execution), which the API can neither stop nor delete.
# Outside the VPC: it only reaches SQS and DynamoDB. Its 25s timeout stays under the DLQ's 30s
# default visibility timeout.

resource "aws_iam_role" "doc_ingestion_dlq_recovery" {
  name_prefix        = substr("${local.stack_name}-DocIngestionDlqRecoveryFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "doc_ingestion_dlq_recovery" {
  name = "DocIngestionDlqRecoveryFnServiceRoleDefaultPolicyE899051C"
  role = aws_iam_role.doc_ingestion_dlq_recovery.id
  policy = jsonencode({
    Statement = [
      { Action = local.sqs_consume, Effect = "Allow", Resource = aws_sqs_queue.dlq["doc-ingestion"].arn },
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.work["doc-ingestion"].arn },
      {
        Action    = "dynamodb:UpdateItem"
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["NS#*"] } }
        Effect    = "Allow"
        Resource  = aws_dynamodb_table.sources.arn
        Sid       = "FailNotAdmittedSourceItems"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "doc_ingestion_dlq_recovery" {
  function_name    = "${local.name_prefix}-sources-doc-ingestion-dlq-recovery"
  role             = aws_iam_role.doc_ingestion_dlq_recovery.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/DocIngestionDlqRecoveryFn.zip"
  source_code_hash = lookup(local.zip_hash, "DocIngestionDlqRecoveryFn", null)
  timeout          = 25
  memory_size      = 128

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "DocIngestionDlqRecoveryFn")
      error_message = local.zip_missing
    }
  }

  environment {
    variables = merge({
      DOC_INGESTION_QUEUE_URL = aws_sqs_queue.work["doc-ingestion"].url
      SOURCES_TABLE           = aws_dynamodb_table.sources.name
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.doc_ingestion_dlq_recovery, aws_iam_role_policy_attachment.lambda]
}

resource "aws_lambda_event_source_mapping" "doc_ingestion_dlq_recovery" {
  event_source_arn = aws_sqs_queue.dlq["doc-ingestion"].arn
  function_name    = aws_lambda_function.doc_ingestion_dlq_recovery.function_name
  batch_size       = 1
}


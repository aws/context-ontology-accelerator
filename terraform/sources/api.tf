# The sources API (registration, scans, review, stop, delete; invoked by the API stack) and the
# EventBridge Scheduler group and role its recurring rescans run under.

resource "aws_iam_role" "sources_api" {
  name               = "${local.name_prefix}-sources-api-role"
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "sources_api" {
  name = "SourcesApiFnServiceRoleDefaultPolicyB252053D"
  role = aws_iam_role.sources_api.id
  policy = jsonencode({
    Statement = concat([
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      {
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${local.idempotency_table}"
        Sid      = "IdempotencyRecords"
      },
      {
        Action   = "s3:GetBucketTagging"
        Effect   = "Allow"
        Resource = "*"
        Sid      = "ReadSourceBucketTags"
      },
      {
        Action   = "sts:AssumeRole"
        Effect   = "Allow"
        Resource = aws_iam_role.federation_provisioner.arn
        Sid      = "AssumeFederationProvisionerRole"
      },
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.scan_jobs_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.scan_jobs_table_arns
      },
      {
        Action   = local.ddb_read_write
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.work["db-scan"].arn },
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.work["graph-verify"].arn },
      ], [
      {
        Action   = local.sqs_send
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["doc-ingestion"].arn
      },
      {
        Action   = local.sqs_send
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["bulk-review"].arn
      },
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.work["delete"].arn },
      {
        Action   = "states:StartExecution"
        Effect   = "Allow"
        Resource = aws_sfn_state_machine.doc_deletion.arn
      },
      {
        Action   = "states:StopExecution"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:states:${var.aws_region}:${local.account_id}:execution:${aws_sfn_state_machine.doc_ingestion.name}:*"
      },
      {
        Action   = "states:StartExecution"
        Effect   = "Allow"
        Resource = aws_sfn_state_machine.doc_run_cleanup.arn
      },
      {
        Action   = "states:DescribeExecution"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:states:${var.aws_region}:${local.account_id}:execution:${aws_sfn_state_machine.doc_run_cleanup.name}:*"
      },
      { Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn },
      {
        Action = ["datazone:Search", "datazone:GetAsset", "datazone:DeleteAsset"]
        Effect = "Allow"
        Resource = [
          "arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/${local.domain_id}",
          "arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/${local.domain_id}/*",
        ]
      },
      {
        Action = ["glue:GetTags", "glue:GetDatabase"]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/*",
        ]
        Sid = "GlueOwnershipTagRead"
      },
      {
        Action   = ["athena:CreateDataCatalog", "athena:DeleteDataCatalog", "athena:GetDataCatalog"]
        Effect   = "Allow"
        Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:datacatalog/${local.fed_resource_prefix}*"
        Sid      = "AthenaDataCatalogLifecycle"
      },
      {
        Action   = ["athena:TagResource", "athena:ListTagsForResource"]
        Effect   = "Allow"
        Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:datacatalog/${local.fed_resource_prefix}*"
        Sid      = "AthenaDataCatalogTagging"
      },
      {
        # Source-create refuses a custom connector whose function is not tagged for the caller's namespace.
        Action   = "lambda:ListTags"
        Effect   = "Allow"
        Resource = "arn:aws:lambda:${var.aws_region}:*:function:*"
        Sid      = "CustomConnectorBindingTagRead"
      },
      {
        Action   = ["ssm:PutParameter", "ssm:DeleteParameter"]
        Effect   = "Allow"
        Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/${var.env}/connectors/databricks/sources/*"
        Sid      = "DatabricksSourceConfigWrite"
      },
      {
        Action   = "ssm:GetParameter"
        Effect   = "Allow"
        Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/${var.env}/connectors/databricks/deployment/function-arn"
        Sid      = "ReadDatabricksConnectorArnParam"
      },
      {
        Action    = "sts:AssumeRole"
        Condition = { Null = { "sts:ExternalId" = "false" } }
        Effect    = "Allow"
        Resource  = "arn:aws:iam::*:role/${local.name_prefix}-datasource-access-*"
        Sid       = "AssumeRoleDatasourceAccessValidation"
      },
      {
        Action   = "dynamodb:TransactWriteItems"
        Effect   = "Allow"
        Resource = [aws_dynamodb_table.sources.arn, aws_dynamodb_table.source_scan_jobs.arn]
      },
      { Action = "s3:PutObject", Effect = "Allow", Resource = "${aws_s3_bucket.data.arn}/*/raw/*" },
      {
        Action   = "secretsmanager:DescribeSecret"
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:${local.account_id}:secret:*"
        Sid      = "DescribeSecretForNamespaceBinding"
      },
      {
        Action   = ["s3:GetObject", "s3:PutObject"]
        Effect   = "Allow"
        Resource = "${aws_s3_bucket.data.arn}/*/rescan-backup/*"
      },
      { Action = "s3:ListBucket", Effect = "Allow", Resource = aws_s3_bucket.data.arn },
      {
        Action = [
          "scheduler:CreateSchedule",
          "scheduler:UpdateSchedule",
          "scheduler:DeleteSchedule",
          "scheduler:GetSchedule",
        ]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:scheduler:${var.aws_region}:${local.account_id}:schedule/${local.name_prefix}-sources-rescan/*"
        Sid      = "ManageRescanSchedules"
      },
      {
        Action    = "iam:PassRole"
        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
        Effect    = "Allow"
        Resource  = aws_iam_role.rescan_scheduler.arn
        Sid       = "PassRescanSchedulerRole"
      },
      {
        Action = [
          "events:PutRule",
          "events:PutTargets",
          "events:DeleteRule",
          "events:RemoveTargets",
          "events:DescribeRule",
        ]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/${local.name_prefix}-glue-rescan-*"
        Sid      = "ManageGlueEventRules"
      },
    ])
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "sources_api" {
  function_name    = "${local.name_prefix}-sources-api"
  role             = aws_iam_role.sources_api.arn
  runtime          = "python3.12"
  handler          = "coa_sources.api.sources_handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/SourcesApiFn.zip"
  source_code_hash = lookup(local.zip_hash, "SourcesApiFn", null)
  timeout          = 30
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "SourcesApiFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE                      = aws_dynamodb_table.sources.name
      SOURCE_SCAN_JOBS_TABLE             = aws_dynamodb_table.source_scan_jobs.name
      NAMESPACES_TABLE                   = local.namespaces_table_name
      SCAN_QUEUE_URL                     = aws_sqs_queue.work["db-scan"].url
      INGESTION_QUEUE_URL                = aws_sqs_queue.work["doc-ingestion"].url
      REVIEW_QUEUE_URL                   = aws_sqs_queue.work["bulk-review"].url
      SOURCE_DELETE_QUEUE_URL            = aws_sqs_queue.work["delete"].url
      BUCKET_NAME                        = aws_s3_bucket.data.bucket
      DELETION_STATE_MACHINE_ARN         = aws_sfn_state_machine.doc_deletion.arn
      RUN_CLEANUP_STATE_MACHINE_ARN      = aws_sfn_state_machine.doc_run_cleanup.arn
      ALLOWED_ORIGIN                     = local.allowed_origin
      SMUS_DOMAIN_ID                     = local.domain_id
      PROJECT_ACCESS_ROLE_ARN            = local.project_access_role_arn
      FEDERATION_PROVISIONER_ROLE_ARN    = aws_iam_role.federation_provisioner.arn
      CONSUMER_QUERY_ROLE_SSM_PARAM      = "${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
      RESOURCE_PREFIX                    = "${local.name_prefix}-"
      RESOURCE_TAG_PREFIX                = var.resource_prefix
      DATABRICKS_CONFIG_SSM_PREFIX       = "${local.ssm_prefix}/${var.env}/connectors/databricks/sources"
      DATABRICKS_CONNECTOR_ARN_SSM_PARAM = "${local.ssm_prefix}/${var.env}/connectors/databricks/deployment/function-arn"
      IDEMPOTENCY_TABLE                  = local.idempotency_table
      RESCAN_SCHEDULE_GROUP              = "${local.name_prefix}-sources-rescan"
      # By name, not the function's own ARN attribute, as the CDK builds it.
      RESCAN_TARGET_ARN        = "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-sources-api"
      RESCAN_SCHEDULE_ROLE_ARN = aws_iam_role.rescan_scheduler.arn
      GLUE_EVENT_QUEUE_ARN     = aws_sqs_queue.work["glue-event"].arn
      GLUE_EVENT_RULE_PREFIX   = "${local.name_prefix}-glue-rescan"
      GRAPH_VERIFY_QUEUE_URL   = aws_sqs_queue.work["graph-verify"].url
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.sources_api, aws_iam_role_policy_attachment.lambda]
}

# Recurring rescans: the API creates one schedule per source in this group, run as this role.
resource "aws_scheduler_schedule_group" "rescan" {
  name = "${local.name_prefix}-sources-rescan"
}

resource "aws_iam_role" "rescan_scheduler" {
  name               = "${local.name_prefix}-sources-rescan-scheduler"
  description        = "Assumed by EventBridge Scheduler to invoke the Sources API Lambda for recurring rescans."
  assume_role_policy = local.service_trust["scheduler"]
}

resource "aws_iam_role_policy" "rescan_scheduler" {
  name = "RescanSchedulerRoleDefaultPolicyF163AA4D"
  role = aws_iam_role.rescan_scheduler.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "lambda:InvokeFunction"
        Effect   = "Allow"
        Resource = [aws_lambda_function.sources_api.arn, "${aws_lambda_function.sources_api.arn}:*"]
      },
    ]
    Version = "2012-10-17"
  })
}


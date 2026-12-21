# The stack's functions, shared settings, and the database pipeline's functions: the connector
# (discovery), the scan trigger and reaper, the bulk review and source delete workers, and the Glue
# event rescan. The document pipeline's functions are in documents.tf, the sources API in api.tf,
# the federation provisioner in federation.tf, the graph verify in graph.tf.
#
# Every IAM role keeps its CDK DefaultPolicy statements in order, with the policy's CDK logical
# id as its inline name, and gets a Terraform-generated name after a recognizable prefix where
# CloudFormation generates the whole name.

locals {
  zip_dir = "${path.module}/../build/sources"
  # Read through fileset so `validate` (CI) passes without the zips; each function's precondition
  # fails `plan` until build-lambda-assets.mjs has built them.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/sources: run `node terraform/scripts/build-lambda-assets.mjs sources` before plan."

  service_trust = { for s in ["lambda", "states", "ecs-tasks", "scheduler"] : s => jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "${s}.amazonaws.com" } }]
  }) }

  # The action lists of the CDK's Table, Bucket, Queue and Repository grants.
  ddb_read       = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"]
  ddb_read_write = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:BatchWriteItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"]
  ddb_stream     = ["dynamodb:GetRecords", "dynamodb:GetShardIterator"]
  s3_read_write  = ["s3:GetObject*", "s3:GetBucket*", "s3:List*", "s3:DeleteObject*", "s3:PutObject", "s3:PutObjectLegalHold", "s3:PutObjectRetention", "s3:PutObjectTagging", "s3:PutObjectVersionTagging", "s3:Abort*"]
  sqs_send       = ["sqs:SendMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"]
  sqs_consume    = ["sqs:ReceiveMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
  ecr_pull       = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"]

  sources_table_arns    = [aws_dynamodb_table.sources.arn, "${aws_dynamodb_table.sources.arn}/index/*"]
  scan_jobs_table_arns  = [aws_dynamodb_table.source_scan_jobs.arn, "${aws_dynamodb_table.source_scan_jobs.arn}/index/*"]
  namespaces_table_arns = [local.namespaces_table_arn, "${local.namespaces_table_arn}/index/*"]

  # Every function role's managed policies: the VPC functions get the VPC access policy too.
  vpc_function_roles = {
    db_connector           = aws_iam_role.db_connector.name
    federation_provisioner = aws_iam_role.federation_provisioner.name
    db_scan_reaper         = aws_iam_role.db_scan_reaper.name
    db_scan_trigger        = aws_iam_role.db_scan_trigger.name
    bulk_review_worker     = aws_iam_role.bulk_review_worker.name
    source_delete_worker   = aws_iam_role.source_delete_worker.name
    doc_deletion_cleanup   = aws_iam_role.doc_deletion_cleanup.name
    doc_run_cleanup        = aws_iam_role.doc_run_cleanup.name
    doc_ingestion_trigger  = aws_iam_role.doc_ingestion_trigger.name
    sources_api            = aws_iam_role.sources_api.name
    glue_event_rescan      = aws_iam_role.glue_event_rescan.name
    graph_verify           = aws_iam_role.graph_verify.name
  }
  function_role_policies = merge(
    { for k, role in local.vpc_function_roles : "${k}/AWSLambdaBasicExecutionRole" => role },
    { for k, role in local.vpc_function_roles : "${k}/AWSLambdaVPCAccessExecutionRole" => role },
    { "lf_admin/AWSLambdaBasicExecutionRole" = aws_iam_role.lf_admin.name },
    { "doc_ingestion_dlq_recovery/AWSLambdaBasicExecutionRole" = aws_iam_role.doc_ingestion_dlq_recovery.name },
  )
}

resource "aws_iam_role_policy_attachment" "lambda" {
  for_each   = local.function_role_policies
  role       = each.value
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${split("/", each.key)[1]}"
}

# Connector service: discovery of a database source's tables, from the scan state machine.

resource "aws_iam_role" "db_connector" {
  name_prefix        = substr("${local.stack_name}-DbConnectorFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "db_connector" {
  name = "DbConnectorFnServiceRoleDefaultPolicy35BEB347"
  role = aws_iam_role.db_connector.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "sqs:SendMessage"
        Effect   = "Allow"
        Resource = aws_sqs_queue.dlq["db-connector"].arn
      },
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
      {
        Action   = local.ddb_read
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      { Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn },
      {
        Action = [
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetPartitions",
          "glue:GetConnection",
          "glue:GetCatalog",
          "glue:GetCatalogs",
          "glue:GetTags",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:table/*/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:connection/*",
        ]
        Sid = "GlueCatalogAccess"
      },
      {
        Action = [
          "athena:StartQueryExecution",
          "athena:GetQueryExecution",
          "athena:GetQueryResults",
          "athena:StopQueryExecution",
          "athena:GetWorkGroup",
        ]
        Effect   = "Allow"
        Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/*"
        Sid      = "AthenaEnumSampling"
      },
      {
        Action   = "athena:GetDataCatalog"
        Effect   = "Allow"
        Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:datacatalog/${local.fed_resource_prefix}*"
        Sid      = "CustomConnectorCatalogRead"
      },
      {
        Action = "lambda:InvokeFunction"
        Condition = {
          "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" }
          StringEquals               = { "aws:ResourceTag/coa:connector" = "true" }
        }
        Effect   = "Allow"
        Resource = "arn:aws:lambda:${var.aws_region}:*:function:*"
        Sid      = "AthenaFederationConnectorInvoke"
      },
      {
        Action = "lambda:InvokeFunction"
        Condition = {
          "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" }
          StringNotEquals            = { "aws:ResourceTag/coa:connector" = "true" }
        }
        Effect   = "Deny"
        Resource = "arn:aws:lambda:*:${local.account_id}:function:*"
        Sid      = "DenyAthenaInvokeOfUntaggedFunctions"
      },
      {
        # Discovery re-checks a custom connector's <prefix>:namespace binding tag before invoking
        # it. Account-wildcard like the invoke grant: the connector lives in the customer's account.
        Action   = "lambda:ListTags"
        Effect   = "Allow"
        Resource = "arn:aws:lambda:${var.aws_region}:*:function:*"
        Sid      = "CustomConnectorBindingTagRead"
      },
      {
        Action   = "lakeformation:GetDataAccess"
        Effect   = "Allow"
        Resource = "*"
        Sid      = "LakeFormationSelectForSampling"
      },
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [local.athena_spill_bucket_arn, "${local.athena_spill_bucket_arn}/*"]
      },
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
      },
      {
        Action   = "ssm:GetParameter"
        Effect   = "Allow"
        Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
        Sid      = "ReadConsumerQueryRoleArn"
      },
      {
        Action   = "sts:AssumeRole"
        Effect   = "Allow"
        Resource = aws_iam_role.federation_provisioner.arn
        Sid      = "AssumeLfGrantorForSelfHeal"
      },
      {
        Action = "secretsmanager:GetSecretValue"
        Condition = {
          StringEquals = { "aws:ResourceAccount" = local.account_id }
          Null         = { "secretsmanager:ResourceTag/${local.ns_tag_key}" = "false" }
        }
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:*:secret:*"
        Sid      = "SecretsManagerCustomerProvided"
      },
      {
        Action   = "secretsmanager:DescribeSecret"
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:${local.account_id}:secret:*"
        Sid      = "DescribeSecretForNamespaceBinding"
      },
      {
        Action    = "sts:AssumeRole"
        Condition = { Null = { "sts:ExternalId" = "false" } }
        Effect    = "Allow"
        Resource  = "arn:aws:iam::*:role/${local.name_prefix}-datasource-access-*"
        Sid       = "AssumeRoleCoaManaged"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "db_connector" {
  function_name    = "${local.name_prefix}-sources-db-connector"
  role             = aws_iam_role.db_connector.arn
  runtime          = "python3.12"
  handler          = "coa_sources.database.pipeline.discovery_handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/DbConnectorFn.zip"
  source_code_hash = lookup(local.zip_hash, "DbConnectorFn", null)
  timeout          = 900
  memory_size      = 1024

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "DbConnectorFn")
      error_message = local.zip_missing
    }
  }

  dead_letter_config {
    target_arn = aws_sqs_queue.dlq["db-connector"].arn
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group, local.discovery_ocsp_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE                 = aws_dynamodb_table.sources.name
      SOURCE_SCAN_JOBS_TABLE        = aws_dynamodb_table.source_scan_jobs.name
      NAMESPACES_TABLE              = local.namespaces_table_name
      SMUS_DOMAIN_ID                = local.domain_id
      PROJECT_ACCESS_ROLE_ARN       = local.project_access_role_arn
      RESOURCE_TAG_PREFIX           = var.resource_prefix
      DATAZONE_WRITE_PARALLELISM    = "10"
      MAX_TABLES_PER_SOURCE         = "10000"
      ATHENA_SPILL_BUCKET           = local.athena_spill_bucket
      ATHENA_WORKGROUP              = "${local.name_prefix}-sources-discovery"
      RESOURCE_PREFIX               = "${local.name_prefix}-"
      BUCKET_NAME                   = aws_s3_bucket.data.bucket
      LF_GRANTOR_ROLE_ARN           = aws_iam_role.federation_provisioner.arn
      CONSUMER_QUERY_ROLE_SSM_PARAM = "${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.db_connector, aws_iam_role_policy_attachment.lambda, aws_athena_workgroup.discovery]
}

# Scan reaper: records SCAN_FAILED for a scan execution that timed out, aborted or failed outside
# a catch (DbScanReaperRule in pipelines.tf), and releases a finished document ingestion's admission
# slot, marking a source still SCANNING failed (DocIngestionReaperRule).

resource "aws_iam_role" "db_scan_reaper" {
  name_prefix        = substr("${local.stack_name}-DbScanReaperFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "db_scan_reaper" {
  name = "DbScanReaperFnServiceRoleDefaultPolicy9CB581C4"
  role = aws_iam_role.db_scan_reaper.id
  policy = jsonencode({
    Statement = [
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.reaper_failures.arn },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "db_scan_reaper" {
  function_name    = "${local.name_prefix}-sources-db-scan-reaper"
  role             = aws_iam_role.db_scan_reaper.arn
  runtime          = "python3.12"
  handler          = "coa_sources.database.pipeline.reaper_handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/DbScanReaperFn.zip"
  source_code_hash = lookup(local.zip_hash, "DbScanReaperFn", null)
  timeout          = 30
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "DbScanReaperFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE                   = aws_dynamodb_table.sources.name
      DOC_INGESTION_STATE_MACHINE_ARN = aws_sfn_state_machine.doc_ingestion.arn
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.db_scan_reaper, aws_iam_role_policy_attachment.lambda]
}

# configureAsyncInvoke: an event the reaper still fails after two retries, or that waited six
# hours, goes to the reaper failures queue.
resource "aws_lambda_function_event_invoke_config" "db_scan_reaper" {
  function_name                = aws_lambda_function.db_scan_reaper.function_name
  qualifier                    = "$LATEST"
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 21600

  destination_config {
    on_failure {
      destination = aws_sqs_queue.reaper_failures.arn
    }
  }

  depends_on = [aws_iam_role_policy.db_scan_reaper]
}

# Scan trigger: starts the scan state machine for each message on the scan queue.

resource "aws_iam_role" "db_scan_trigger" {
  name_prefix        = substr("${local.stack_name}-DbScanTriggerFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "db_scan_trigger" {
  name = "DbScanTriggerFnServiceRoleDefaultPolicy6480241B"
  role = aws_iam_role.db_scan_trigger.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "states:StartExecution"
        Effect   = "Allow"
        Resource = aws_sfn_state_machine.db_scan.arn
      },
      {
        Action   = local.sqs_consume
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["db-scan"].arn
      },
    ]
    Version = "2012-10-17"
  })
}

# Code.fromAsset(Paths.sourcesDatabaseTrigger): a plain directory, zipped as is.
data "archive_file" "db_scan_trigger" {
  type        = "zip"
  source_dir  = "${path.module}/../../packages/sources/database/trigger"
  output_path = "${path.module}/build/db-scan-trigger.zip"
}

resource "aws_lambda_function" "db_scan_trigger" {
  function_name    = "${local.name_prefix}-sources-db-scan-trigger"
  role             = aws_iam_role.db_scan_trigger.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  filename         = data.archive_file.db_scan_trigger.output_path
  source_code_hash = data.archive_file.db_scan_trigger.output_base64sha256
  timeout          = 30
  memory_size      = 128

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({ STATE_MACHINE_ARN = aws_sfn_state_machine.db_scan.arn }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.db_scan_trigger, aws_iam_role_policy_attachment.lambda]
}

# Bulk review worker: the DataZone asset revisions of an ApproveSource or RejectSource, queued by
# the sources API.

resource "aws_iam_role" "bulk_review_worker" {
  name_prefix        = substr("${local.stack_name}-BulkReviewWorkerFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "bulk_review_worker" {
  name = "BulkReviewWorkerFnServiceRoleDefaultPolicy27F511AB"
  role = aws_iam_role.bulk_review_worker.id
  policy = jsonencode({
    Statement = [
      {
        Action   = local.sqs_consume
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["bulk-review"].arn
      },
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
      {
        Action   = local.ddb_read
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      { Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn },
      {
        Action   = local.sqs_send
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["bulk-review"].arn
      },
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "bulk_review_worker" {
  function_name    = "${local.name_prefix}-sources-bulk-review-worker"
  role             = aws_iam_role.bulk_review_worker.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/BulkReviewWorkerFn.zip"
  source_code_hash = lookup(local.zip_hash, "BulkReviewWorkerFn", null)
  timeout          = 300
  memory_size      = 512

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "BulkReviewWorkerFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE                 = aws_dynamodb_table.sources.name
      SOURCE_SCAN_JOBS_TABLE        = aws_dynamodb_table.source_scan_jobs.name
      NAMESPACES_TABLE              = local.namespaces_table_name
      SMUS_DOMAIN_ID                = local.domain_id
      PROJECT_ACCESS_ROLE_ARN       = local.project_access_role_arn
      BULK_REVIEW_PARALLELISM       = "10"
      REVIEW_QUEUE_URL              = aws_sqs_queue.work["bulk-review"].url
      BUCKET_NAME                   = aws_s3_bucket.data.bucket
      BULK_REVIEW_MAX_RECEIVE_COUNT = tostring(local.work_queues["bulk-review"].max_receive_count)
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.bulk_review_worker, aws_iam_role_policy_attachment.lambda]
}

# Source delete worker: the DataZone cleanup of a deleted source.

resource "aws_iam_role" "source_delete_worker" {
  name_prefix        = substr("${local.stack_name}-SourceDeleteWorkerFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "source_delete_worker" {
  name = "SourceDeleteWorkerFnServiceRoleDefaultPolicyA7E092BB"
  role = aws_iam_role.source_delete_worker.id
  policy = jsonencode({
    Statement = [
      { Action = local.sqs_consume, Effect = "Allow", Resource = aws_sqs_queue.work["delete"].arn },
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      {
        Action   = local.ddb_read
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = [local.namespaces_table_arn]
      },
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.scan_jobs_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.scan_jobs_table_arns
      },
      { Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn },
      {
        Action   = ["events:DeleteRule", "events:RemoveTargets"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/${local.name_prefix}-glue-rescan-*"
        Sid      = "RemoveGlueEventRules"
      },
      {
        Action   = "scheduler:DeleteSchedule"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:scheduler:${var.aws_region}:${local.account_id}:schedule/${local.name_prefix}-sources-rescan/*"
        Sid      = "DeleteRescanSchedules"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "source_delete_worker" {
  function_name    = "${local.name_prefix}-sources-delete-worker"
  role             = aws_iam_role.source_delete_worker.arn
  runtime          = "python3.12"
  handler          = "coa_sources.api.source_deletion_worker.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/SourceDeleteWorkerFn.zip"
  source_code_hash = lookup(local.zip_hash, "SourceDeleteWorkerFn", null)
  timeout          = 900
  memory_size      = 512

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "SourceDeleteWorkerFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE             = aws_dynamodb_table.sources.name
      NAMESPACES_TABLE          = local.namespaces_table_name
      SOURCE_SCAN_JOBS_TABLE    = aws_dynamodb_table.source_scan_jobs.name
      SMUS_DOMAIN_ID            = local.domain_id
      PROJECT_ACCESS_ROLE_ARN   = local.project_access_role_arn
      RESOURCE_PREFIX           = "${local.name_prefix}-"
      DATAZONE_CLEANUP_BUDGET_S = "840"
      GLUE_EVENT_RULE_PREFIX    = "${local.name_prefix}-glue-rescan"
      RESCAN_SCHEDULE_GROUP     = "${local.name_prefix}-sources-rescan"
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.source_delete_worker, aws_iam_role_policy_attachment.lambda]
}

# Glue event rescan: queues a rescan when a registered Glue table changes (the per-source rules
# the sources API creates send to the glue-event queue).

resource "aws_iam_role" "glue_event_rescan" {
  name_prefix        = substr("${local.stack_name}-GlueEventRescanFnServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "glue_event_rescan" {
  name = "GlueEventRescanFnServiceRoleDefaultPolicy9EB198A2"
  role = aws_iam_role.glue_event_rescan.id
  policy = jsonencode({
    Statement = [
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
      {
        Action   = "dynamodb:GetItem"
        Effect   = "Allow"
        Resource = local.namespaces_table_arn
        Sid      = "ReadNamespaceLanguage"
      },
      { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.work["db-scan"].arn },
      {
        Action   = local.sqs_consume
        Effect   = "Allow"
        Resource = aws_sqs_queue.work["glue-event"].arn
      },
      {
        Action   = ["events:DeleteRule", "events:RemoveTargets"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/${local.name_prefix}-glue-rescan-*"
        Sid      = "RemoveGlueEventRules"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "glue_event_rescan" {
  function_name    = "${local.name_prefix}-sources-glue-event-rescan"
  role             = aws_iam_role.glue_event_rescan.arn
  runtime          = "python3.12"
  handler          = "coa_sources.database.glue_event_rescan_handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/GlueEventRescanFn.zip"
  source_code_hash = lookup(local.zip_hash, "GlueEventRescanFn", null)
  timeout          = 30
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "GlueEventRescanFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE          = aws_dynamodb_table.sources.name
      SOURCE_SCAN_JOBS_TABLE = aws_dynamodb_table.source_scan_jobs.name
      SCAN_QUEUE_URL         = aws_sqs_queue.work["db-scan"].url
      ALLOWED_ORIGIN         = local.allowed_origin
      NAMESPACES_TABLE       = local.namespaces_table_name
      GLUE_EVENT_RULE_PREFIX = "${local.name_prefix}-glue-rescan"
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.glue_event_rescan, aws_iam_role_policy_attachment.lambda]
}


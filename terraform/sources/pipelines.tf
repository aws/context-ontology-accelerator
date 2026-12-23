# The four state machines and their roles: the database scan (discovery, federation, enrichment
# task), the document ingestion (preprocessing and KG build tasks), the document deletion and the run
# cleanup of a stopped document run; and the reaper rules that record a failed source for an
# execution that ends outside a catch.
#
# Each definition is the CDK's DefinitionString with its substitutions as references.

# Database scan pipeline.

resource "aws_iam_role" "db_scan_state_machine" {
  name_prefix        = substr("${local.stack_name}-DbScanStateMachineRole", 0, 38)
  assume_role_policy = local.service_trust["states"]
}

resource "aws_iam_role_policy" "db_scan_state_machine" {
  name = "DbScanStateMachineRoleDefaultPolicy61D9693A"
  role = aws_iam_role.db_scan_state_machine.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "dynamodb:UpdateItem"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${aws_dynamodb_table.source_scan_jobs.name}"
      },
      {
        Action   = "lambda:InvokeFunction"
        Effect   = "Allow"
        Resource = [aws_lambda_function.db_connector.arn, "${aws_lambda_function.db_connector.arn}:*"]
      },
      {
        Action = "lambda:InvokeFunction"
        Effect = "Allow"
        Resource = [
          aws_lambda_function.federation_provisioner.arn,
          "${aws_lambda_function.federation_provisioner.arn}:*",
        ]
      },
      {
        Action   = "ecs:RunTask"
        Effect   = "Allow"
        Resource = "arn:${element(split(":", aws_ecs_task_definition.db_enrichment.arn), 1)}:${element(split(":", aws_ecs_task_definition.db_enrichment.arn), 2)}:${element(split(":", aws_ecs_task_definition.db_enrichment.arn), 3)}:${element(split(":", aws_ecs_task_definition.db_enrichment.arn), 4)}:${element(split("/", element(split(":", aws_ecs_task_definition.db_enrichment.arn), 5)), 0)}/${element(split("/", element(split(":", aws_ecs_task_definition.db_enrichment.arn), 5)), 1)}:*"
      },
      { Action = ["ecs:StopTask", "ecs:DescribeTasks"], Effect = "Allow", Resource = "*" },
      {
        Action   = "iam:PassRole"
        Effect   = "Allow"
        Resource = [aws_iam_role.db_enrichment_task.arn, aws_iam_role.db_enrichment_execution.arn]
      },
      {
        Action   = ["events:PutTargets", "events:PutRule", "events:DescribeRule"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/StepFunctionsGetEventsForECSTaskRule"
      },
      {
        Action   = "dynamodb:UpdateItem"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${aws_dynamodb_table.sources.name}"
      },
    ]
    Version = "2012-10-17"
  })
}

# The enrichment task times out after dbScanEnrichmentTimeoutMinutes, the state machine 2 minutes
# later, so the catchable States.Timeout always fires first and routes to SCAN_FAILED.
resource "aws_sfn_state_machine" "db_scan" {
  name     = "${local.name_prefix}-sources-db-scan-pipeline"
  role_arn = aws_iam_role.db_scan_state_machine.arn
  definition = jsonencode({
    StartAt = "DbUpdateStatusDiscovering"
    States = {
      DbUpdateStatusDiscovering = {
        Next       = "DbDiscovery"
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key                       = { PK = { "S.$" = "$.scanJobPK" }, SK = { "S.$" = "$.scanJobSK" } }
          TableName                 = aws_dynamodb_table.source_scan_jobs.name
          ExpressionAttributeNames  = { "#s" = "status", "#u" = "updatedAt" }
          ExpressionAttributeValues = { ":s" = { S = "DISCOVERING" }, ":u" = { "S.$" = "$$.State.EnteredTime" } }
          UpdateExpression          = "SET #s = :s, #u = :u"
        }
      }
      DbDiscovery = {
        Next = "DbFederation"
        Retry = [
          {
            ErrorEquals = [
              "TransientScanError",
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
              "Lambda.TooManyRequestsException",
            ]
            IntervalSeconds = 5
            MaxAttempts     = 3
            BackoffRate     = 2
          },
        ]
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "DbUpdateStatusFailed" }]
        Type       = "Task"
        ResultPath = "$.discoveryResult"
        Resource   = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = { FunctionName = aws_lambda_function.db_connector.arn, "Payload.$" = "$" }
      }
      DbFederation = {
        Next = "DbUpdateStatusEnriching"
        Retry = [
          {
            ErrorEquals = [
              "Lambda.ClientExecutionTimeoutException",
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
            ]
            IntervalSeconds = 2
            MaxAttempts     = 6
            BackoffRate     = 2
          },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 5, MaxAttempts = 2, BackoffRate = 2 },
        ]
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "DbUpdateStatusFailed" }]
        Type       = "Task"
        ResultPath = "$.federationResult"
        Resource   = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = { FunctionName = aws_lambda_function.federation_provisioner.arn, "Payload.$" = "$" }
      }
      DbUpdateStatusEnriching = {
        Next       = "DbEnrichment"
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key                       = { PK = { "S.$" = "$.scanJobPK" }, SK = { "S.$" = "$.scanJobSK" } }
          TableName                 = aws_dynamodb_table.source_scan_jobs.name
          ExpressionAttributeNames  = { "#s" = "status", "#u" = "updatedAt" }
          ExpressionAttributeValues = { ":s" = { S = "ENRICHING" }, ":u" = { "S.$" = "$$.State.EnteredTime" } }
          UpdateExpression          = "SET #s = :s, #u = :u"
        }
      }
      DbEnrichment = {
        Next = "DbUpdateStatusCompleted"
        Retry = [
          {
            ErrorEquals     = ["ECS.ServiceException", "ECS.AmazonECSException"]
            IntervalSeconds = 30
            MaxAttempts     = 3
            BackoffRate     = 2
          },
        ]
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "DbUpdateStatusFailed" }]
        Type           = "Task"
        TimeoutSeconds = var.db_scan_enrichment_timeout_minutes * 60
        ResultPath     = "$.enrichmentResult"
        Resource       = "arn:${local.partition}:states:::ecs:runTask.sync"
        Parameters = {
          Cluster        = aws_ecs_cluster.db_enrichment.arn
          TaskDefinition = "${local.name_prefix}-sources-db-enrichment-agent"
          NetworkConfiguration = {
            AwsvpcConfiguration = {
              Subnets        = local.private_subnet_ids
              SecurityGroups = [local.ecs_security_group]
            }
          }
          Overrides = {
            ContainerOverrides = [
              {
                Name = "${local.name_prefix}-sources-db-enrichment-agent"
                Environment = [
                  { Name = "DATASOURCE_ID", "Value.$" = "$.datasourceId" },
                  { Name = "SCAN_JOB_ID", "Value.$" = "$.scanJobId" },
                  { Name = "SCAN_JOB_SK", "Value.$" = "$.scanJobSK" },
                  { Name = "NAMESPACE_ID", "Value.$" = "$.namespaceId" },
                  { Name = "NAMESPACE_LANGUAGE", "Value.$" = "$.namespaceLanguage" },
                  { Name = "SCAN_TYPE", "Value.$" = "$.scanType" },
                  { Name = "IS_RESCAN", "Value.$" = "$.isRescan" },
                  {
                    Name      = "RESCAN_REVIEW_NEEDED"
                    "Value.$" = "$.discoveryResult.Payload.reviewNeeded"
                  },
                ]
              },
            ]
          }
          LaunchType      = "FARGATE"
          PlatformVersion = "LATEST"
        }
      }
      DbUpdateStatusCompleted = {
        End        = true
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key                       = { PK = { "S.$" = "$.scanJobPK" }, SK = { "S.$" = "$.scanJobSK" } }
          TableName                 = aws_dynamodb_table.source_scan_jobs.name
          ExpressionAttributeNames  = { "#s" = "status", "#u" = "updatedAt" }
          ExpressionAttributeValues = { ":s" = { S = "COMPLETED" }, ":u" = { "S.$" = "$$.State.EnteredTime" } }
          UpdateExpression          = "SET #s = :s, #u = :u"
        }
      }
      DbUpdateStatusFailed = {
        Next       = "DbUpdateSourceStatusScanFailed"
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key                       = { PK = { "S.$" = "$.scanJobPK" }, SK = { "S.$" = "$.scanJobSK" } }
          TableName                 = aws_dynamodb_table.source_scan_jobs.name
          ExpressionAttributeNames  = { "#s" = "status", "#u" = "updatedAt" }
          ExpressionAttributeValues = { ":s" = { S = "FAILED" }, ":u" = { "S.$" = "$$.State.EnteredTime" } }
          UpdateExpression          = "SET #s = :s, #u = :u"
        }
      }
      DbUpdateSourceStatusScanFailed = {
        Next = "DbScanFailed"
        Catch = [
          {
            ErrorEquals = ["DynamoDB.ConditionalCheckFailedException"]
            ResultPath  = "$.sourceStatusSkipped"
            Next        = "DbScanFailed"
          },
        ]
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key = {
            PK = { "S.$" = "States.Format('NS#{}', $.namespaceId)" }
            SK = { "S.$" = "States.Format('SRC#{}', $.sourceId)" }
          }
          TableName           = aws_dynamodb_table.sources.name
          ConditionExpression = "attribute_exists(PK) AND (attribute_not_exists(#run) OR #run <= :run)"
          ExpressionAttributeNames = {
            "#s"   = "status"
            "#u"   = "updatedAt"
            "#l"   = "lastScanJobId"
            "#run" = "currentScanJobId"
          }
          ExpressionAttributeValues = {
            ":s"   = { S = "SCAN_FAILED" }
            ":u"   = { "S.$" = "$$.State.EnteredTime" }
            ":l"   = { "S.$" = "$.scanJobSK" }
            ":run" = { "S.$" = "$.scanJobSK" }
          }
          UpdateExpression = "SET #s = :s, #u = :u, #l = :l"
        }
      }
      DbScanFailed = { Type = "Fail", Error = "ScanError", Cause = "Scan pipeline failed" }
    }
    TimeoutSeconds = (var.db_scan_enrichment_timeout_minutes + 2) * 60
  })

  depends_on = [aws_iam_role_policy.db_scan_state_machine]
}

# Reaper: a scan execution that timed out, aborted or failed outside a catch records SCAN_FAILED.
resource "aws_cloudwatch_event_rule" "db_scan_reaper" {
  name_prefix = substr("${local.stack_name}-DbScanReaperRule", 0, 38)
  event_pattern = jsonencode({
    source        = ["aws.states"]
    "detail-type" = ["Step Functions Execution Status Change"]
    detail = {
      stateMachineArn = [aws_sfn_state_machine.db_scan.arn]
      status          = ["TIMED_OUT", "ABORTED", "FAILED"]
    }
  })
}

resource "aws_cloudwatch_event_target" "db_scan_reaper" {
  rule      = aws_cloudwatch_event_rule.db_scan_reaper.name
  target_id = "Target0"
  arn       = aws_lambda_function.db_scan_reaper.arn

  dead_letter_config {
    arn = aws_sqs_queue.reaper_failures.arn
  }
}

resource "aws_lambda_permission" "db_scan_reaper" {
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.db_scan_reaper.arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.db_scan_reaper.arn
}

# Document ingestion pipeline.

resource "aws_iam_role" "doc_ingestion_state_machine" {
  name_prefix        = substr("${local.stack_name}-SourcesDocIngestionStateMachineRole", 0, 38)
  assume_role_policy = local.service_trust["states"]
}

resource "aws_iam_role_policy" "doc_ingestion_state_machine" {
  name = "SourcesDocIngestionStateMachineRoleDefaultPolicy59D4B7F5"
  role = aws_iam_role.doc_ingestion_state_machine.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "dynamodb:UpdateItem"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${aws_dynamodb_table.sources.name}"
      },
      {
        Action   = "ecs:RunTask"
        Effect   = "Allow"
        Resource = "arn:${element(split(":", aws_ecs_task_definition.preprocessing.arn), 1)}:${element(split(":", aws_ecs_task_definition.preprocessing.arn), 2)}:${element(split(":", aws_ecs_task_definition.preprocessing.arn), 3)}:${element(split(":", aws_ecs_task_definition.preprocessing.arn), 4)}:${element(split("/", element(split(":", aws_ecs_task_definition.preprocessing.arn), 5)), 0)}/${element(split("/", element(split(":", aws_ecs_task_definition.preprocessing.arn), 5)), 1)}:*"
      },
      { Action = ["ecs:StopTask", "ecs:DescribeTasks"], Effect = "Allow", Resource = "*" },
      {
        Action   = "iam:PassRole"
        Effect   = "Allow"
        Resource = [aws_iam_role.preprocessing_task.arn, aws_iam_role.preprocessing_execution.arn]
      },
      {
        Action   = ["events:PutTargets", "events:PutRule", "events:DescribeRule"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/StepFunctionsGetEventsForECSTaskRule"
      },
      {
        Action   = "ecs:RunTask"
        Effect   = "Allow"
        Resource = "arn:${element(split(":", aws_ecs_task_definition.kg_build.arn), 1)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 2)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 3)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 4)}:${element(split("/", element(split(":", aws_ecs_task_definition.kg_build.arn), 5)), 0)}/${element(split("/", element(split(":", aws_ecs_task_definition.kg_build.arn), 5)), 1)}:*"
      },
      {
        Action   = "iam:PassRole"
        Effect   = "Allow"
        Resource = [aws_iam_role.kg_build_task.arn, aws_iam_role.kg_build_execution.arn]
      },
    ]
    Version = "2012-10-17"
  })
}


resource "aws_sfn_state_machine" "doc_ingestion" {
  name     = "${local.name_prefix}-sources-doc-ingestion-pipeline"
  role_arn = aws_iam_role.doc_ingestion_state_machine.arn
  definition = jsonencode({
    StartAt = "DocUpdateStatusIngesting"
    States = {
      DocUpdateStatusIngesting = {
        Next       = "SourcesPreProcessing"
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key = {
            PK = { "S.$" = "States.Format('NS#{}', $.namespace_id)" }
            SK = { "S.$" = "States.Format('SRC#{}', $.doc_source_id)" }
          }
          TableName           = aws_dynamodb_table.sources.name
          ConditionExpression = "#r = :r AND #g = :g AND #c = :none AND #s = :expected"
          ExpressionAttributeNames = {
            "#s" = "status"
            "#u" = "updatedAt"
            "#r" = "currentRunId"
            "#g" = "ingestionGeneration"
            "#c" = "cancellationState"
          }
          ExpressionAttributeValues = {
            ":s"        = { S = "SCANNING" }
            ":u"        = { "S.$" = "$$.State.EnteredTime" }
            ":r"        = { "S.$" = "$.run_id" }
            ":g"        = { "N.$" = "States.Format('{}', $.ingestion_generation)" }
            ":none"     = { S = "NONE" }
            ":expected" = { S = "REGISTERED" }
          }
          UpdateExpression = "SET #s = :s, #u = :u"
        }
      }
      # The task writes its own summary (status, file counts, issues) to the source and returns
      # nothing; a run where every file failed exits non-zero and takes the catch.
      SourcesPreProcessing = {
        Next = "SourcesStagingPrefix"
        # Launch and monitoring failures only: retrying an application failure would bill every
        # vision page again.
        Retry = [
          {
            ErrorEquals     = ["ECS.ServiceException", "ECS.AmazonECSException"]
            IntervalSeconds = 30
            MaxAttempts     = 3
            BackoffRate     = 2
          },
        ]
        Catch          = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "DocUpdateStatusFailed" }]
        Type           = "Task"
        TimeoutSeconds = 28800
        ResultPath     = null
        Resource       = "arn:${local.partition}:states:::ecs:runTask.sync"
        Parameters = {
          Cluster        = aws_ecs_cluster.preprocessing.arn
          TaskDefinition = "${local.name_prefix}-sources-doc-preprocessing"
          NetworkConfiguration = {
            AwsvpcConfiguration = {
              Subnets        = local.private_subnet_ids
              SecurityGroups = [local.ecs_security_group]
            }
          }
          Overrides = {
            ContainerOverrides = [
              {
                Name = "preprocessing"
                Environment = [
                  { Name = "DOC_SOURCE_ID", "Value.$" = "$.doc_source_id" },
                  { Name = "NAMESPACE_ID", "Value.$" = "$.namespace_id" },
                  { Name = "S3_PREFIXES", "Value.$" = "$.s3_prefixes_csv" },
                  {
                    Name      = "PDF_TEXT_EXTRACTION"
                    "Value.$" = "$.extraction_config.pdf_text_extraction"
                  },
                  {
                    Name      = "ENABLE_TABLE_EXTRACTION"
                    "Value.$" = "$.extraction_config.enable_table_extraction"
                  },
                  { Name = "SOURCE_BUCKET_ARN", "Value.$" = "$.source_bucket_arn_str" },
                  { Name = "ROLE_ARN", "Value.$" = "$.role_arn_str" },
                  { Name = "RUN_ID", "Value.$" = "$.run_id" },
                  {
                    Name      = "INGESTION_GENERATION"
                    "Value.$" = "States.Format('{}', $.ingestion_generation)"
                  },
                ]
              },
            ]
          }
          LaunchType      = "FARGATE"
          PlatformVersion = "LATEST"
        }
      }
      # Must equal the prefix the preprocessing task builds from the same ids.
      SourcesStagingPrefix = {
        Type       = "Pass"
        ResultPath = "$.preprocessResult"
        Parameters = {
          "staging_prefix.$" = "States.Format('{}/staging/{}/{}/', $.namespace_id, $.doc_source_id, $.run_id)"
        }
        Next = "SourcesKGBuild"
      }
      SourcesKGBuild = {
        End = true
        Retry = [
          {
            ErrorEquals     = ["ECS.ServiceException", "ECS.AmazonECSException"]
            IntervalSeconds = 30
            MaxAttempts     = 3
            BackoffRate     = 2
          },
        ]
        Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "DocUpdateStatusFailed" }]
        Type       = "Task"
        ResultPath = "$.kgBuildResult"
        Resource   = "arn:${local.partition}:states:::ecs:runTask.sync"
        Parameters = {
          Cluster        = aws_ecs_cluster.kg_build.arn
          TaskDefinition = "${local.name_prefix}-sources-doc-kg-build"
          NetworkConfiguration = {
            AwsvpcConfiguration = {
              Subnets        = local.private_subnet_ids
              SecurityGroups = [local.ecs_security_group]
            }
          }
          Overrides = {
            ContainerOverrides = [
              {
                Name = "${local.name_prefix}-sources-doc-kg-build"
                Environment = [
                  { Name = "DOC_SOURCE_ID", "Value.$" = "$.doc_source_id" },
                  { Name = "NAMESPACE_ID", "Value.$" = "$.namespace_id" },
                  { Name = "NAMESPACE_LANGUAGE", "Value.$" = "$.namespace_language" },
                  { Name = "TENANT_ID", "Value.$" = "$.tenant_id" },
                  { Name = "RUN_ID", "Value.$" = "$.run_id" },
                  {
                    Name      = "INGESTION_GENERATION"
                    "Value.$" = "States.Format('{}', $.ingestion_generation)"
                  },
                  { Name = "STAGING_PREFIX", "Value.$" = "$.preprocessResult.staging_prefix" },
                  { Name = "EXTRACTION_MODE", "Value.$" = "$.extraction_config.extraction_mode" },
                  {
                    Name      = "USE_BATCH_INFERENCE"
                    "Value.$" = "$.extraction_config.use_batch_inference"
                  },
                  {
                    Name      = "ENABLE_VERSIONING"
                    "Value.$" = "$.extraction_config.enable_versioning"
                  },
                  {
                    Name      = "ENABLE_PROPOSITION_EXTRACTION"
                    "Value.$" = "$.extraction_config.enable_proposition_extraction"
                  },
                  {
                    Name      = "INFER_ENTITY_CLASSIFICATIONS"
                    "Value.$" = "$.extraction_config.infer_entity_classifications"
                  },
                  {
                    Name      = "PREFERRED_ENTITY_CLASSIFICATIONS"
                    "Value.$" = "$.extraction_config.preferred_entity_classifications"
                  },
                  { Name = "PREFERRED_TOPICS", "Value.$" = "$.extraction_config.preferred_topics" },
                  {
                    Name      = "ENABLE_TABLE_EXTRACTION"
                    "Value.$" = "$.extraction_config.enable_table_extraction"
                  },
                  { Name = "CHUNK_SIZE", "Value.$" = "$.extraction_config.chunk_size" },
                  { Name = "CHUNK_OVERLAP", "Value.$" = "$.extraction_config.chunk_overlap" },
                  {
                    Name      = "BEDROCK_MODEL_ARN"
                    "Value.$" = "$.extraction_config.bedrock_model_arn"
                  },
                  {
                    Name      = "DELETE_PREV_VERSIONS"
                    "Value.$" = "$.extraction_config.delete_prev_versions"
                  },
                  # Ontology-guided extraction: the trigger always sets both keys (empty = no ontology).
                  { Name = "ONTOLOGY_S3_URI", "Value.$" = "$.extraction_config.ontology_s3_uri" },
                  { Name = "ONTOLOGY_AUTHORITY", "Value.$" = "$.extraction_config.ontology_authority" },
                ]
              },
            ]
          }
          LaunchType      = "FARGATE"
          PlatformVersion = "LATEST"
        }
      }
      DocUpdateStatusFailed = {
        Next = "DocIngestionFailed"
        Retry = [
          { ErrorEquals = ["DynamoDB.ConditionalCheckFailedException"], MaxAttempts = 0 },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 2, MaxAttempts = 3, BackoffRate = 2 },
        ]
        Catch = [
          {
            ErrorEquals = ["DynamoDB.ConditionalCheckFailedException"]
            ResultPath  = "$.failureReasonKept"
            Next        = "DocIngestionFailed"
          },
        ]
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key = {
            PK = { "S.$" = "States.Format('NS#{}', $.namespace_id)" }
            SK = { "S.$" = "States.Format('SRC#{}', $.doc_source_id)" }
          }
          TableName           = aws_dynamodb_table.sources.name
          ConditionExpression = "#r = :r AND #g = :g AND #c = :none AND (attribute_not_exists(#committed) OR #committed <> :r) AND (attribute_exists(PK) AND #s <> :s)"
          ExpressionAttributeNames = {
            "#s"         = "status"
            "#u"         = "updatedAt"
            "#r"         = "currentRunId"
            "#g"         = "ingestionGeneration"
            "#c"         = "cancellationState"
            "#e"         = "errorMessage"
            "#committed" = "committedRunId"
          }
          ExpressionAttributeValues = {
            ":s"    = { S = "SCAN_FAILED" }
            ":u"    = { "S.$" = "$$.State.EnteredTime" }
            ":r"    = { "S.$" = "$.run_id" }
            ":g"    = { "N.$" = "States.Format('{}', $.ingestion_generation)" }
            ":none" = { S = "NONE" }
            ":e"    = { "S.$" = "$.error.Cause" }
          }
          UpdateExpression = "SET #s = :s, #u = :u, #e = :e"
        }
      }
      DocIngestionFailed = { Type = "Fail", Error = "IngestionError", Cause = "Ingestion pipeline failed" }
    }
    TimeoutSeconds = 86400
  })

  depends_on = [aws_iam_role_policy.doc_ingestion_state_machine]
}

# Every terminal status of an ingestion releases its admission slot; a failure status also marks a
# source still SCANNING failed. The scan reaper handles both.
resource "aws_cloudwatch_event_rule" "doc_ingestion_reaper" {
  name_prefix = substr("${local.stack_name}-DocIngestionReaperRule", 0, 38)
  event_pattern = jsonencode({
    source        = ["aws.states"]
    "detail-type" = ["Step Functions Execution Status Change"]
    detail = {
      stateMachineArn = [aws_sfn_state_machine.doc_ingestion.arn]
      status          = ["SUCCEEDED", "TIMED_OUT", "ABORTED", "FAILED"]
    }
  })
}

resource "aws_cloudwatch_event_target" "doc_ingestion_reaper" {
  rule      = aws_cloudwatch_event_rule.doc_ingestion_reaper.name
  target_id = "Target0"
  arn       = aws_lambda_function.db_scan_reaper.arn

  dead_letter_config {
    arn = aws_sqs_queue.reaper_failures.arn
  }
}

resource "aws_lambda_permission" "doc_ingestion_reaper" {
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.db_scan_reaper.arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.doc_ingestion_reaper.arn
}

# Document deletion pipeline.

resource "aws_iam_role" "doc_deletion_state_machine" {
  name_prefix        = substr("${local.stack_name}-SourcesDocDeletionStateMachineRole", 0, 38)
  assume_role_policy = local.service_trust["states"]
}

resource "aws_iam_role_policy" "doc_deletion_state_machine" {
  name = "SourcesDocDeletionStateMachineRoleDefaultPolicy6C9BD97F"
  role = aws_iam_role.doc_deletion_state_machine.id
  policy = jsonencode({
    Statement = [
      {
        Action = "lambda:InvokeFunction"
        Effect = "Allow"
        Resource = [
          aws_lambda_function.doc_deletion_cleanup.arn,
          "${aws_lambda_function.doc_deletion_cleanup.arn}:*",
        ]
      },
      {
        Action   = "ecs:RunTask"
        Effect   = "Allow"
        Resource = "arn:${element(split(":", aws_ecs_task_definition.kg_build.arn), 1)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 2)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 3)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 4)}:${element(split("/", element(split(":", aws_ecs_task_definition.kg_build.arn), 5)), 0)}/${element(split("/", element(split(":", aws_ecs_task_definition.kg_build.arn), 5)), 1)}:*"
      },
      { Action = ["ecs:StopTask", "ecs:DescribeTasks"], Effect = "Allow", Resource = "*" },
      {
        Action   = "iam:PassRole"
        Effect   = "Allow"
        Resource = [aws_iam_role.kg_build_task.arn, aws_iam_role.kg_build_execution.arn]
      },
      {
        Action   = ["events:PutTargets", "events:PutRule", "events:DescribeRule"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/StepFunctionsGetEventsForECSTaskRule"
      },
      {
        Action   = "dynamodb:DeleteItem"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${aws_dynamodb_table.sources.name}"
      },
      {
        Action   = "dynamodb:UpdateItem"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${aws_dynamodb_table.sources.name}"
      },
    ]
    Version = "2012-10-17"
  })
}


resource "aws_sfn_state_machine" "doc_deletion" {
  name     = "${local.name_prefix}-sources-doc-deletion-pipeline"
  role_arn = aws_iam_role.doc_deletion_state_machine.arn
  definition = jsonencode({
    StartAt = "SourcesDocCleanupS3"
    States = {
      SourcesDocCleanupS3 = {
        Next = "SourcesDocGraphCleanup"
        Retry = [
          {
            ErrorEquals = [
              "Lambda.ClientExecutionTimeoutException",
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
            ]
            IntervalSeconds = 2
            MaxAttempts     = 6
            BackoffRate     = 2
          },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 2, MaxAttempts = 3, BackoffRate = 2 },
        ]
        Catch = [
          {
            ErrorEquals = ["States.ALL"]
            ResultPath  = "$.error"
            Next        = "DocUpdateStatusDeleteFailed"
          },
        ]
        Type       = "Task"
        ResultPath = "$.cleanupResult"
        ResultSelector = {
          "namespace_id.$"  = "$.Payload.namespace_id"
          "doc_source_id.$" = "$.Payload.doc_source_id"
          "tenant_id.$"     = "$.Payload.tenant_id"
        }
        Resource   = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = { FunctionName = aws_lambda_function.doc_deletion_cleanup.arn, "Payload.$" = "$" }
      }
      SourcesDocGraphCleanup = {
        Next = "SourcesDocDeleteDdbRecord"
        Retry = [
          {
            ErrorEquals     = ["ECS.ServiceException", "ECS.AmazonECSException"]
            IntervalSeconds = 30
            MaxAttempts     = 3
            BackoffRate     = 2
          },
        ]
        Catch = [
          {
            ErrorEquals = ["States.ALL"]
            ResultPath  = "$.error"
            Next        = "DocUpdateStatusDeleteFailed"
          },
        ]
        Type       = "Task"
        ResultPath = "$.graphCleanupResult"
        Resource   = "arn:${local.partition}:states:::ecs:runTask.sync"
        Parameters = {
          Cluster        = aws_ecs_cluster.kg_build.arn
          TaskDefinition = "${local.name_prefix}-sources-doc-kg-build"
          NetworkConfiguration = {
            AwsvpcConfiguration = {
              Subnets        = local.private_subnet_ids
              SecurityGroups = [local.ecs_security_group]
            }
          }
          Overrides = {
            ContainerOverrides = [
              {
                Name    = "${local.name_prefix}-sources-doc-kg-build"
                Command = ["python", "-m", "coa_sources.documents.kg_build.graph_cleanup"]
                Environment = [
                  { Name = "DOC_SOURCE_ID", "Value.$" = "$.doc_source_id" },
                  { Name = "NAMESPACE_ID", "Value.$" = "$.namespace_id" },
                  { Name = "TENANT_ID", "Value.$" = "$.tenant_id" },
                  { Name = "NEPTUNE_ENDPOINT", Value = local.neptune_endpoint },
                  { Name = "OPENSEARCH_ENDPOINT", Value = local.opensearch_endpoint },
                ]
              },
            ]
          }
          LaunchType      = "FARGATE"
          PlatformVersion = "LATEST"
        }
      }
      SourcesDocDeleteDdbRecord = {
        End = true
        Catch = [
          {
            ErrorEquals = ["States.ALL"]
            ResultPath  = "$.error"
            Next        = "DocUpdateStatusDeleteFailed"
          },
        ]
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:deleteItem"
        Parameters = {
          Key = {
            PK = { "S.$" = "States.Format('NS#{}', $.namespace_id)" }
            SK = { "S.$" = "States.Format('SRC#{}', $.doc_source_id)" }
          }
          TableName                 = aws_dynamodb_table.sources.name
          ConditionExpression       = "#s = :deleting AND #dr = :delete_run"
          ExpressionAttributeNames  = { "#s" = "status", "#dr" = "deletionRunId" }
          ExpressionAttributeValues = { ":deleting" = { S = "DELETING" }, ":delete_run" = { "S.$" = "$.deletion_run_id" } }
        }
      }
      DocUpdateStatusDeleteFailed = {
        Next       = "DocDeletionFailed"
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::dynamodb:updateItem"
        Parameters = {
          Key = {
            PK = { "S.$" = "States.Format('NS#{}', $.namespace_id)" }
            SK = { "S.$" = "States.Format('SRC#{}', $.doc_source_id)" }
          }
          TableName                = aws_dynamodb_table.sources.name
          ConditionExpression      = "#s = :deleting AND #dr = :delete_run"
          ExpressionAttributeNames = { "#s" = "status", "#dr" = "deletionRunId", "#u" = "updatedAt", "#e" = "errorMessage" }
          ExpressionAttributeValues = {
            ":deleting"   = { S = "DELETING" }
            ":delete_run" = { "S.$" = "$.deletion_run_id" }
            ":failed"     = { S = "DELETE_FAILED" }
            ":u"          = { "S.$" = "$$.State.EnteredTime" }
            ":e"          = { "S.$" = "$.error.Cause" }
          }
          UpdateExpression = "SET #s = :failed, #u = :u, #e = :e"
        }
      }
      DocDeletionFailed = { Type = "Fail", Error = "DeletionError", Cause = "Deletion pipeline failed" }
    }
    TimeoutSeconds = 7200
  })

  depends_on = [aws_iam_role_policy.doc_deletion_state_machine]
}

# Run cleanup of a stopped document run: wait for the stopped task to exit, clean the run's graph
# rows (KG build task), delete its staging, finalize the stop; any failure records STOP_FAILED.

locals {
  # The state machine's timeout is the quiescence wait plus the worst case of the other states, so
  # a state always times out first (worstCaseSeconds in sources-stack.ts): the graph task (90 min,
  # one TaskFailed retry, ECS start retries), the staging delete (5 min, StagingNotEmpty and
  # catch-all retries, Lambda service retries), finalize and the error path's fail_stop (twice the
  # 5 min step with its retries), plus 10 minutes. None of them depends on a variable.
  run_cleanup_worst_case_seconds = 19050
}

resource "aws_iam_role" "doc_run_cleanup_state_machine" {
  name_prefix        = substr("${local.stack_name}-SourcesDocRunCleanupStateMachineRole", 0, 38)
  assume_role_policy = local.service_trust["states"]
}

resource "aws_iam_role_policy" "doc_run_cleanup_state_machine" {
  name = "SourcesDocRunCleanupStateMachineRoleDefaultPolicyBECED191"
  role = aws_iam_role.doc_run_cleanup_state_machine.id
  policy = jsonencode({
    Statement = [
      {
        Action   = "ecs:RunTask"
        Effect   = "Allow"
        Resource = "arn:${element(split(":", aws_ecs_task_definition.kg_build.arn), 1)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 2)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 3)}:${element(split(":", aws_ecs_task_definition.kg_build.arn), 4)}:${element(split("/", element(split(":", aws_ecs_task_definition.kg_build.arn), 5)), 0)}/${element(split("/", element(split(":", aws_ecs_task_definition.kg_build.arn), 5)), 1)}:*"
      },
      { Action = ["ecs:StopTask", "ecs:DescribeTasks"], Effect = "Allow", Resource = "*" },
      {
        Action   = "iam:PassRole"
        Effect   = "Allow"
        Resource = [aws_iam_role.kg_build_task.arn, aws_iam_role.kg_build_execution.arn]
      },
      {
        Action   = ["events:PutTargets", "events:PutRule", "events:DescribeRule"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:events:${var.aws_region}:${local.account_id}:rule/StepFunctionsGetEventsForECSTaskRule"
      },
      {
        Action   = "lambda:InvokeFunction"
        Effect   = "Allow"
        Resource = [aws_lambda_function.doc_run_cleanup.arn, "${aws_lambda_function.doc_run_cleanup.arn}:*"]
      },
    ]
    Version = "2012-10-17"
  })
}


resource "aws_sfn_state_machine" "doc_run_cleanup" {
  name     = "${local.name_prefix}-sources-doc-run-cleanup"
  role_arn = aws_iam_role.doc_run_cleanup_state_machine.arn
  definition = jsonencode({
    StartAt = "DocRunCleanupQuiescence"
    States = {
      DocRunCleanupQuiescence = { Type = "Wait", Seconds = var.doc_run_cleanup_quiescence_seconds, Next = "SourcesDocRunGraphCleanup" }
      SourcesDocRunGraphCleanup = {
        Next = "SourcesDocRunDeleteStaging"
        Retry = [
          {
            ErrorEquals     = ["ECS.ServiceException", "ECS.AmazonECSException"]
            IntervalSeconds = 30
            MaxAttempts     = 3
            BackoffRate     = 2
          },
          { ErrorEquals = ["States.TaskFailed"], IntervalSeconds = 60, MaxAttempts = 1 },
        ]
        Catch = [
          {
            ErrorEquals = ["States.ALL"]
            ResultPath  = "$.error"
            Next        = "SourcesDocRunRecordStopFailed"
          },
        ]
        Type           = "Task"
        TimeoutSeconds = 5400
        ResultPath     = null
        Resource       = "arn:${local.partition}:states:::ecs:runTask.sync"
        Parameters = {
          Cluster        = aws_ecs_cluster.kg_build.arn
          TaskDefinition = "${local.name_prefix}-sources-doc-kg-build"
          NetworkConfiguration = {
            AwsvpcConfiguration = {
              Subnets        = local.private_subnet_ids
              SecurityGroups = [local.ecs_security_group]
            }
          }
          Overrides = {
            ContainerOverrides = [
              {
                Name    = "${local.name_prefix}-sources-doc-kg-build"
                Command = ["python", "-m", "coa_sources.documents.kg_build.run_graph_cleanup"]
                Environment = [
                  { Name = "DOC_SOURCE_ID", "Value.$" = "$.doc_source_id" },
                  { Name = "NAMESPACE_ID", "Value.$" = "$.namespace_id" },
                  { Name = "TENANT_ID", "Value.$" = "$.tenant_id" },
                  { Name = "CLEANUP_RUN_ID", "Value.$" = "$.run_id" },
                  { Name = "NEPTUNE_ENDPOINT", Value = local.neptune_endpoint },
                  { Name = "OPENSEARCH_ENDPOINT", Value = local.opensearch_endpoint },
                ]
              },
            ]
          }
          LaunchType      = "FARGATE"
          PlatformVersion = "LATEST"
        }
      }
      SourcesDocRunDeleteStaging = {
        Next = "SourcesDocRunFinalizeStop"
        Retry = [
          {
            ErrorEquals = [
              "Lambda.ClientExecutionTimeoutException",
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
            ]
            IntervalSeconds = 2
            MaxAttempts     = 6
            BackoffRate     = 2
          },
          {
            ErrorEquals     = ["StagingNotEmptyError"]
            IntervalSeconds = 60
            MaxAttempts     = 5
            BackoffRate     = 2
          },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 2, MaxAttempts = 3, BackoffRate = 2 },
        ]
        Catch = [
          {
            ErrorEquals = ["States.ALL"]
            ResultPath  = "$.error"
            Next        = "SourcesDocRunRecordStopFailed"
          },
        ]
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.doc_run_cleanup.arn
          Payload = {
            "namespace_id.$"         = "$.namespace_id"
            "doc_source_id.$"        = "$.doc_source_id"
            "run_id.$"               = "$.run_id"
            "ingestion_generation.$" = "$.ingestion_generation"
            "cleanup_attempt.$"      = "$.cleanup_attempt"
            action                   = "delete_staging"
            "bucket_name.$"          = "$.bucket_name"
          }
        }
      }
      SourcesDocRunFinalizeStop = {
        End = true
        Retry = [
          {
            ErrorEquals = [
              "Lambda.ClientExecutionTimeoutException",
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
            ]
            IntervalSeconds = 2
            MaxAttempts     = 6
            BackoffRate     = 2
          },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 2, MaxAttempts = 3, BackoffRate = 2 },
        ]
        Catch = [
          {
            ErrorEquals = ["States.ALL"]
            ResultPath  = "$.error"
            Next        = "SourcesDocRunRecordStopFailed"
          },
        ]
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.doc_run_cleanup.arn
          Payload = {
            "namespace_id.$"         = "$.namespace_id"
            "doc_source_id.$"        = "$.doc_source_id"
            "run_id.$"               = "$.run_id"
            "ingestion_generation.$" = "$.ingestion_generation"
            "cleanup_attempt.$"      = "$.cleanup_attempt"
            action                   = "finalize_stop"
            "stop_requested_at.$"    = "$.stop_requested_at"
          }
        }
      }
      SourcesDocRunRecordStopFailed = {
        Next = "DocRunCleanupFailed"
        Retry = [
          {
            ErrorEquals = [
              "Lambda.ClientExecutionTimeoutException",
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
            ]
            IntervalSeconds = 2
            MaxAttempts     = 6
            BackoffRate     = 2
          },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 2, MaxAttempts = 3, BackoffRate = 2 },
        ]
        Type       = "Task"
        ResultPath = null
        Resource   = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.doc_run_cleanup.arn
          Payload = {
            "namespace_id.$"         = "$.namespace_id"
            "doc_source_id.$"        = "$.doc_source_id"
            "run_id.$"               = "$.run_id"
            "ingestion_generation.$" = "$.ingestion_generation"
            "cleanup_attempt.$"      = "$.cleanup_attempt"
            action                   = "fail_stop"
            "error.$"                = "$.error"
          }
        }
      }
      DocRunCleanupFailed = {
        Type  = "Fail"
        Error = "RunCleanupFailed"
        Cause = "The stopped run's data could not be removed; the source is STOP_FAILED"
      }
    }
    TimeoutSeconds = var.doc_run_cleanup_quiescence_seconds + local.run_cleanup_worst_case_seconds
  })

  depends_on = [aws_iam_role_policy.doc_run_cleanup_state_machine]
}

# Reaper: every cleanup that closes without SUCCEEDED ends the source STOP_FAILED, so STOPPING
# always ends. Events the function could not take land in the reaper DLQ.
resource "aws_cloudwatch_event_rule" "doc_run_cleanup_reaper" {
  name_prefix = substr("${local.stack_name}-DocRunCleanupReaperRule", 0, 38)
  event_pattern = jsonencode({
    source        = ["aws.states"]
    "detail-type" = ["Step Functions Execution Status Change"]
    detail = {
      stateMachineArn = [aws_sfn_state_machine.doc_run_cleanup.arn]
      status          = ["TIMED_OUT", "ABORTED", "FAILED"]
    }
  })
}

resource "aws_cloudwatch_event_target" "doc_run_cleanup_reaper" {
  rule      = aws_cloudwatch_event_rule.doc_run_cleanup_reaper.name
  target_id = "Target0"
  arn       = aws_lambda_function.doc_run_cleanup.arn

  dead_letter_config {
    arn = aws_sqs_queue.dlq["doc-run-cleanup-reaper"].arn
  }

  retry_policy {
    maximum_event_age_in_seconds = 7200
    maximum_retry_attempts       = 4
  }
}

resource "aws_lambda_permission" "doc_run_cleanup_reaper" {
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.doc_run_cleanup.arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.doc_run_cleanup_reaper.arn
}

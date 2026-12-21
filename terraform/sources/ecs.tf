# The three Fargate tasks the state machines run: the database enrichment agent (the scan's
# enrichment step), the document preprocessing and the document KG build (the ingestion's two
# steps), each with its cluster, log group, task and execution roles; the role Bedrock batch
# inference jobs run as; and the AOSS data access policy of the KG build. Pre-built image mode only
# (see variables.tf): no runtime_platform, so the tasks run on X86_64 as the CDK's do, and the
# images must be amd64.
#
# The log groups are kept on destroy in prod (skip_destroy), where the CDK retains them.

# Database enrichment agent.

resource "aws_ecs_cluster" "db_enrichment" {
  name = "${local.name_prefix}-sources-db-enrichment-cluster"
}

resource "aws_cloudwatch_log_group" "db_enrichment" {
  name              = "/ecs/${local.name_prefix}-sources-db-enrichment-agent"
  retention_in_days = 30
  skip_destroy      = local.is_prod
}

resource "aws_ecs_task_definition" "db_enrichment" {
  family                   = "${local.name_prefix}-sources-db-enrichment-agent"
  cpu                      = "2048"
  memory                   = "8192"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  task_role_arn            = aws_iam_role.db_enrichment_task.arn
  execution_role_arn       = aws_iam_role.db_enrichment_execution.arn

  container_definitions = jsonencode([{
    name      = "${local.name_prefix}-sources-db-enrichment-agent"
    image     = local.ecr_image.db_enrichment
    essential = true
    environment = [for k, v in merge({
      SOURCES_TABLE           = aws_dynamodb_table.sources.name
      SOURCE_SCAN_JOBS_TABLE  = aws_dynamodb_table.source_scan_jobs.name
      NAMESPACES_TABLE        = local.namespaces_table_name
      SMUS_DOMAIN_ID          = local.domain_id
      PROJECT_ACCESS_ROLE_ARN = local.project_access_role_arn
      # ECS injects no region, and the Bedrock and ApplyGuardrail calls must target this one.
      AWS_DEFAULT_REGION    = var.aws_region
      BEDROCK_REGION        = var.aws_region
      BEDROCK_CHAT_MODEL_ID = var.bedrock_chat_model_id
      # Without it the enrichment's Bedrock calls run unguarded.
      }, local.guardrails ? {
      GUARDRAIL_SSM_PARAM = "${local.ssm_prefix}/bedrock/retrieval-guardrail-id"
    } : {}, local.brand_env) : { name = k, value = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.db_enrichment.name
        "awslogs-stream-prefix" = "sources-db-enrichment"
        "awslogs-region"        = var.aws_region
      }
    }
  }])
}

resource "aws_iam_role" "db_enrichment_task" {
  name_prefix        = substr("${local.stack_name}-DbEnrichmentTaskDefTaskRole", 0, 38)
  assume_role_policy = local.service_trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "db_enrichment_task" {
  name = "DbEnrichmentTaskDefTaskRoleDefaultPolicy0946DBEF"
  role = aws_iam_role.db_enrichment_task.id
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
        Action = "bedrock:InvokeModel"
        Effect = "Allow"
        Resource = [
          "arn:aws:bedrock:*::foundation-model/*",
          "arn:aws:bedrock:*:${local.account_id}:inference-profile/*",
        ]
      },
      # Guardrail enforcement on enrichment prompts, and the read of the guardrail id parameter.
      ], [for statement in [
        {
          Action   = "bedrock:ApplyGuardrail"
          Effect   = "Allow"
          Resource = concat(["arn:aws:bedrock:${var.aws_region}:${local.account_id}:guardrail/*"], local.guardrail_profile_arns)
        },
        {
          Action   = "ssm:GetParameter"
          Effect   = "Allow"
          Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/bedrock/retrieval-guardrail-id"
        },
      ] : statement if local.guardrails], [
      {
        Action    = "cloudwatch:PutMetricData"
        Condition = { StringEquals = { "cloudwatch:namespace" = "COA/Guardrails" } }
        Effect    = "Allow"
        Resource  = "*"
      },
      {
        Action    = "secretsmanager:GetSecretValue"
        Condition = { Null = { "secretsmanager:ResourceTag/${local.ns_tag_key}" = "false" } }
        Effect    = "Allow"
        Resource  = "arn:aws:secretsmanager:${var.aws_region}:${local.account_id}:secret:${local.name_prefix}-datasource-*"
        Sid       = "ReadNamespaceBoundCredentialSecret"
      },
      {
        Action    = "sts:AssumeRole"
        Condition = { Null = { "sts:ExternalId" = "false" } }
        Effect    = "Allow"
        Resource  = "arn:aws:iam::*:role/${local.name_prefix}-datasource-access-*"
        Sid       = "AssumeRoleCustomerProvided"
      },
      {
        Action = [
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetDatabase",
          "glue:GetConnection",
          "glue:GetCatalog",
          "glue:GetCatalogs",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:table/*/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:connection/*",
        ]
        Sid = "EnrichmentGlueCatalogAccess"
      },
    ])
    Version = "2012-10-17"
  })
}

resource "aws_iam_role" "db_enrichment_execution" {
  name_prefix        = substr("${local.stack_name}-DbEnrichmentTaskDefExecutionRole", 0, 38)
  assume_role_policy = local.service_trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "db_enrichment_execution" {
  name = "DbEnrichmentTaskDefExecutionRoleDefaultPolicy8794C846"
  role = aws_iam_role.db_enrichment_execution.id
  policy = jsonencode({
    Statement = [
      # grantGuardDutyAgentPull in infra/lib/utils/guardduty-agent.ts: the GuardDuty runtime agent.
      {
        Action   = local.ecr_pull
        Effect   = "Allow"
        Resource = "arn:${local.partition}:ecr:${var.aws_region}:*:repository/aws-guardduty-agent-fargate"
      },
      # The pull grant fromEcrRepository adds for the pre-built image.
      { Action = local.ecr_pull, Effect = "Allow", Resource = var.ecr_repository_arn },
      { Action = "ecr:GetAuthorizationToken", Effect = "Allow", Resource = "*" },
      {
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Effect   = "Allow"
        Resource = "${aws_cloudwatch_log_group.db_enrichment.arn}:*"
      },
    ]
    Version = "2012-10-17"
  })
}

# Document preprocessing (the ingestion's first step): reads the source's files, extracts their
# text (vision pages through Bedrock) and stages it for the KG build. Container Insights is on: task
# metrics tell an OOM kill from a hung model call.

resource "aws_ecs_cluster" "preprocessing" {
  name = "${local.name_prefix}-sources-doc-preprocessing-cluster"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

# Kept in prod: the only per-page record of what the vision model read.
resource "aws_cloudwatch_log_group" "preprocessing" {
  name              = "/ecs/${local.name_prefix}-sources-doc-preprocessing"
  retention_in_days = 30
  skip_destroy      = local.is_prod
}

resource "aws_ecs_task_definition" "preprocessing" {
  family                   = "${local.name_prefix}-sources-doc-preprocessing"
  cpu                      = "4096"
  memory                   = "8192"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  task_role_arn            = aws_iam_role.preprocessing_task.arn
  execution_role_arn       = aws_iam_role.preprocessing_execution.arn

  container_definitions = jsonencode([{
    name      = "preprocessing"
    image     = local.ecr_image.preprocessing
    essential = true
    environment = [for k, v in merge({
      BUCKET_NAME       = aws_s3_bucket.data.bucket
      DOC_SOURCES_TABLE = aws_dynamodb_table.sources.name
      MAX_FILE_SIZE_MB  = "200"
      # ECS injects no region; without this the clients target us-east-1.
      AWS_DEFAULT_REGION        = var.aws_region
      BEDROCK_REGION            = var.aws_region
      CROSS_ACCOUNT_ROLE_PREFIX = var.resource_prefix
      RESOURCE_TAG_PREFIX       = var.resource_prefix
      # Never from the execution input: a caller must not choose the model.
      VISION_MODEL_ID    = var.bedrock_vision_model_id
      VISION_CONCURRENCY = tostring(var.vision_concurrency)
      }, var.vision_max_tokens == null ? {} : {
      VISION_MAX_TOKENS = tostring(var.vision_max_tokens)
      }, var.vision_page_limit == null ? {} : {
      VISION_PAGE_LIMIT = tostring(var.vision_page_limit)
      }, {
      VISION_MAX_OUTPUT_BYTES_PER_PDF = tostring(var.vision_max_output_mb_per_pdf * 1024 * 1024)
    }, local.brand_env) : { name = k, value = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.preprocessing.name
        "awslogs-stream-prefix" = "preprocessing"
        "awslogs-region"        = var.aws_region
      }
    }
  }])
}

resource "aws_iam_role" "preprocessing_task" {
  name_prefix        = substr("${local.stack_name}-SourcesPreProcessingTaskDefTaskRole", 0, 38)
  assume_role_policy = local.service_trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "preprocessing_task" {
  name = "SourcesPreProcessingTaskDefTaskRoleDefaultPolicy56FE23C2"
  role = aws_iam_role.preprocessing_task.id
  policy = jsonencode({
    Statement = [
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
      },
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      # Customer buckets are named at registration; the owner-set namespace tag authorizes each.
      {
        Action   = ["s3:GetObject", "s3:GetObjectTagging", "s3:ListBucket", "s3:GetBucketTagging"]
        Effect   = "Allow"
        Resource = "*"
        Sid      = "ReadCustomerSourceBuckets"
      },
      {
        Action = ["s3:GetObject", "s3:GetObjectTagging", "s3:ListBucket", "s3:GetBucketTagging"]
        Effect = "Deny"
        Resource = [
          local.athena_results_bucket_arn,
          "${local.athena_results_bucket_arn}/*",
          local.athena_spill_bucket_arn,
          "${local.athena_spill_bucket_arn}/*",
          local.ontology_bucket_arn,
          "${local.ontology_bucket_arn}/*",
        ]
        Sid = "DenyPlatformOwnedBuckets"
      },
      {
        Action   = "sts:AssumeRole"
        Effect   = "Allow"
        Resource = "arn:aws:iam::*:role/${var.resource_prefix}-*"
      },
      {
        Action   = ["textract:DetectDocumentText", "textract:AnalyzeDocument"]
        Effect   = "Allow"
        Resource = "*"
      },
      # Vision page reading (pdfTextExtraction vision_llm).
      { Action = "bedrock:InvokeModel", Effect = "Allow", Resource = local.vision_model_invoke_arns },
      # Per-source vision token and invocation counts.
      {
        Action    = "cloudwatch:PutMetricData"
        Condition = { StringEquals = { "cloudwatch:namespace" = "COA/Sources" } }
        Effect    = "Allow"
        Resource  = "*"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_iam_role" "preprocessing_execution" {
  name_prefix        = substr("${local.stack_name}-SourcesPreProcessingTaskDefExecutionRole", 0, 38)
  assume_role_policy = local.service_trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "preprocessing_execution" {
  name = "SourcesPreProcessingTaskDefExecutionRoleDefaultPolicyDD239B34"
  role = aws_iam_role.preprocessing_execution.id
  policy = jsonencode({
    Statement = [
      # grantGuardDutyAgentPull in infra/lib/utils/guardduty-agent.ts: the GuardDuty runtime agent.
      {
        Action   = local.ecr_pull
        Effect   = "Allow"
        Resource = "arn:${local.partition}:ecr:${var.aws_region}:*:repository/aws-guardduty-agent-fargate"
      },
      # The pull grant fromEcrRepository adds for the pre-built image.
      { Action = local.ecr_pull, Effect = "Allow", Resource = var.ecr_repository_arn },
      { Action = "ecr:GetAuthorizationToken", Effect = "Allow", Resource = "*" },
      {
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Effect   = "Allow"
        Resource = "${aws_cloudwatch_log_group.preprocessing.arn}:*"
      },
    ]
    Version = "2012-10-17"
  })
}

# Document KG build. Container Insights is on: task-level memory and CPU metrics are the only way
# to tell an OOM kill of a build apart from a hang.

resource "aws_ecs_cluster" "kg_build" {
  name = "${local.name_prefix}-sources-doc-kg-build-cluster"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "kg_build" {
  name              = "/ecs/${local.name_prefix}-sources-doc-kg-build"
  retention_in_days = 30
  skip_destroy      = local.is_prod
}

resource "aws_ecs_task_definition" "kg_build" {
  family                   = "${local.name_prefix}-sources-doc-kg-build"
  cpu                      = "4096"
  memory                   = "16384"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  task_role_arn            = aws_iam_role.kg_build_task.arn
  execution_role_arn       = aws_iam_role.kg_build_execution.arn

  container_definitions = jsonencode([{
    name      = "${local.name_prefix}-sources-doc-kg-build"
    image     = local.ecr_image.kg_build
    essential = true
    environment = [for k, v in merge({
      BUCKET_NAME              = aws_s3_bucket.data.bucket
      DOC_SOURCES_TABLE        = aws_dynamodb_table.sources.name
      NEPTUNE_ENDPOINT         = local.neptune_endpoint
      OPENSEARCH_ENDPOINT      = local.opensearch_endpoint
      BATCH_INFERENCE_ROLE_ARN = aws_iam_role.batch_inference.arn
      AWS_DEFAULT_REGION       = var.aws_region
      BEDROCK_REGION           = var.aws_region
      # The embedding model must match what serve queries with.
      BEDROCK_EMBED_MODEL_ID   = var.bedrock_embed_model_id
      BEDROCK_EMBED_DIMENSIONS = tostring(var.bedrock_embed_dimensions)
      BEDROCK_CHAT_MODEL_ID    = var.bedrock_chat_model_id
      # Smaller bulk embedding writes keep each AOSS _bulk request's JVM heap low.
      BUILD_BATCH_WRITE_SIZE            = "5"
      EXTRACTION_NUM_WORKERS            = "4"
      EXTRACTION_NUM_THREADS_PER_WORKER = tostring(var.extraction_num_threads_per_worker)
      BUILD_NUM_WORKERS                 = "4"
      DEPENDENCY_LOG_LEVEL              = "INFO"
      # The retrieval guardrail of ingestion-time content screening.
      }, local.guardrails ? {
      RETRIEVAL_GUARDRAIL_ID      = local.guardrail_id
      RETRIEVAL_GUARDRAIL_VERSION = local.guardrail_version
    } : {}, local.brand_env) : { name = k, value = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.kg_build.name
        "awslogs-stream-prefix" = "sources-doc-kg-build"
        "awslogs-region"        = var.aws_region
      }
    }
  }])
}

resource "aws_iam_role" "kg_build_task" {
  name_prefix        = substr("${local.stack_name}-SourcesKgBuildTaskDefTaskRole", 0, 38)
  assume_role_policy = local.service_trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "kg_build_task" {
  name = "SourcesKgBuildTaskDefTaskRoleDefaultPolicyED2B8163"
  role = aws_iam_role.kg_build_task.id
  policy = jsonencode({
    Statement = concat([
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
      },
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      {
        Action = [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
          "neptune-db:GetQueryStatus",
          "neptune-db:CancelQuery",
        ]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${local.neptune_cluster_resource_id}/*"
      },
      {
        Action   = "aoss:APIAccessAll"
        Effect   = "Allow"
        Resource = local.opensearch_collection_arn
      },
      {
        Action = "bedrock:InvokeModel"
        Effect = "Allow"
        Resource = [
          "arn:aws:bedrock:*::foundation-model/*",
          "arn:aws:bedrock:*:${local.account_id}:inference-profile/*",
        ]
      },
      # Ingestion-time content screening.
      ], local.guardrails ? [
      {
        Action   = "bedrock:ApplyGuardrail"
        Effect   = "Allow"
        Resource = concat(["arn:aws:bedrock:${var.aws_region}:${local.account_id}:guardrail/*"], local.guardrail_profile_arns)
      },
      ] : [], [
      {
        Action    = "cloudwatch:PutMetricData"
        Condition = { StringEquals = { "cloudwatch:namespace" = "COA/Guardrails" } }
        Effect    = "Allow"
        Resource  = "*"
      },
      {
        Action = [
          "bedrock:CreateModelInvocationJob",
          "bedrock:GetModelInvocationJob",
          "bedrock:ListModelInvocationJobs",
          "bedrock:StopModelInvocationJob",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:bedrock:*::foundation-model/*",
          "arn:aws:bedrock:*:${local.account_id}:inference-profile/*",
          "arn:aws:bedrock:*:${local.account_id}:model-invocation-job/*",
        ]
      },
      {
        Action    = "iam:PassRole"
        Condition = { StringEquals = { "iam:PassedToService" = "bedrock.amazonaws.com" } }
        Effect    = "Allow"
        Resource  = aws_iam_role.batch_inference.arn
      },
    ])
    Version = "2012-10-17"
  })
}

resource "aws_iam_role" "kg_build_execution" {
  name_prefix        = substr("${local.stack_name}-SourcesKgBuildTaskDefExecutionRole", 0, 38)
  assume_role_policy = local.service_trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "kg_build_execution" {
  name = "SourcesKgBuildTaskDefExecutionRoleDefaultPolicy67F656BB"
  role = aws_iam_role.kg_build_execution.id
  policy = jsonencode({
    Statement = [
      # grantGuardDutyAgentPull in infra/lib/utils/guardduty-agent.ts: the GuardDuty runtime agent.
      {
        Action   = local.ecr_pull
        Effect   = "Allow"
        Resource = "arn:${local.partition}:ecr:${var.aws_region}:*:repository/aws-guardduty-agent-fargate"
      },
      # The pull grant fromEcrRepository adds for the pre-built image.
      { Action = local.ecr_pull, Effect = "Allow", Resource = var.ecr_repository_arn },
      { Action = "ecr:GetAuthorizationToken", Effect = "Allow", Resource = "*" },
      {
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Effect   = "Allow"
        Resource = "${aws_cloudwatch_log_group.kg_build.arn}:*"
      },
    ]
    Version = "2012-10-17"
  })
}

# Bedrock batch inference jobs the KG build starts run as this role.
resource "aws_iam_role" "batch_inference" {
  name = "${local.name_prefix}-sources-doc-bedrock-batch-inference"
  assume_role_policy = jsonencode({
    Statement = [
      {
        Action = "sts:AssumeRole"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.account_id }
          ArnLike = {
            "aws:SourceArn" = "arn:aws:bedrock:${var.aws_region}:${local.account_id}:model-invocation-job/*"
          }
        }
        Effect    = "Allow"
        Principal = { Service = "bedrock.amazonaws.com" }
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_iam_role_policy" "batch_inference" {
  name = "SourcesBatchInferenceRoleDefaultPolicyA297EBF7"
  role = aws_iam_role.batch_inference.id
  policy = jsonencode({
    Statement = [
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [aws_s3_bucket.data.arn, "${aws_s3_bucket.data.arn}/*"]
      },
      {
        Action = "bedrock:InvokeModel"
        Effect = "Allow"
        Resource = [
          "arn:aws:bedrock:*::foundation-model/*",
          "arn:aws:bedrock:*:${local.account_id}:inference-profile/*",
        ]
      },
    ]
    Version = "2012-10-17"
  })
}


# The KG build's index and collection access in the shared collection.
locals {
  # aossName() in infra/lib/context.ts: past 32 characters, the first 25 without trailing dashes
  # plus "-" and the first 6 hex digits of the full name's SHA-256.
  oss_policy_full = "${local.name_prefix}-src-ingestion-access"
  oss_policy_name = length(local.oss_policy_full) <= 32 ? local.oss_policy_full : "${replace(substr(local.oss_policy_full, 0, 25), "/-+$/", "")}-${substr(sha256(local.oss_policy_full), 0, 6)}"
}

resource "aws_opensearchserverless_access_policy" "kg_build" {
  name = local.oss_policy_name
  type = "data"
  policy = jsonencode([{
    Rules = [
      {
        ResourceType = "index"
        Resource     = ["index/${local.opensearch_collection_name}/*"]
        Permission   = ["aoss:CreateIndex", "aoss:UpdateIndex", "aoss:DescribeIndex", "aoss:DeleteIndex", "aoss:ReadDocument", "aoss:WriteDocument"]
      },
      {
        ResourceType = "collection"
        Resource     = ["collection/${local.opensearch_collection_name}"]
        Permission   = ["aoss:CreateCollectionItems", "aoss:DescribeCollectionItems", "aoss:UpdateCollectionItems"]
      },
    ]
    Principal = [aws_iam_role.kg_build_task.arn]
  }])
}

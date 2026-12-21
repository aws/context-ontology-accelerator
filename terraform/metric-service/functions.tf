# The stack's functions: the metric API, the import worker and the import DLQ recovery
# (MetricApiFn, ImportWorkerFn, ImportDlqRecoveryFn), which share one bundlePython asset
# (METRIC_LAMBDA_BUNDLE) built by the CDK into one zip per function (build-lambda-assets.mjs); the
# import-drain guard (importDrainGuard in infra/lib/utils/metric-grant-upgrade.ts); and the AOSS
# data access policy of the two roles granted aoss:APIAccessAll.

locals {
  zip_dir = "${path.module}/../build/metric-service"
  # Read through fileset so `validate` (CI) passes without the zips; each function's precondition
  # fails `plan` until build-lambda-assets.mjs has built them.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/metric-service: run `node terraform/scripts/build-lambda-assets.mjs metric-service` before plan."

  # The action lists of the CDK's Table and Queue grants.
  ddb_read       = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"]
  ddb_read_write = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:BatchWriteItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"]
  ddb_stream     = ["dynamodb:GetRecords", "dynamodb:GetShardIterator"]
  sqs_send       = ["sqs:SendMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"]
  sqs_consume    = ["sqs:ReceiveMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]

  # metricDirectBudgetSeconds in infra/lib/utils/metric-timeouts.ts: 140 s, or 5 s under the Lambda's timeout when lower.
  metric_direct_budget_s = coalesce(var.metric_mcp_budget_s, min(140, var.metric_api_timeout_s - 5))

  # metricGrantMode and, in report mode only, the window it ends with.
  grant_env = merge(
    { METRIC_GRANT_MODE = var.metric_grant_mode },
    var.metric_grant_mode == "report" ? { METRIC_GRANT_REPORT_UNTIL = var.metric_grant_report_until } : {},
  )
  # bedrockModelArn(bedrockModelId, "*", account): three or more dot-separated parts make an
  # inference profile; invoking one also needs the foundation models it routes to.
  embed_model_arn = (length(split(".", var.bedrock_embed_model_id)) >= 3
    ? "arn:aws:bedrock:*:${local.account_id}:inference-profile/${var.bedrock_embed_model_id}"
    : "arn:aws:bedrock:*::foundation-model/${var.bedrock_embed_model_id}"
  )
  bedrock_invoke = { Action = "bedrock:InvokeModel", Effect = "Allow", Resource = [local.embed_model_arn, "arn:aws:bedrock:*::foundation-model/*"] }

  # grantReadData on the sources and namespaces tables: the item actions plus the stream actions.
  catalog_reads = flatten([for arn in [local.sources_table_arn, local.namespaces_table_arn] : [
    { Action = local.ddb_read, Effect = "Allow", Resource = [arn] },
    { Action = local.ddb_stream, Effect = "Allow", Resource = [arn] },
  ]])
  import_jobs_read_write = [
    { Action = local.ddb_read_write, Effect = "Allow", Resource = [aws_dynamodb_table.import_jobs.arn] },
    { Action = local.ddb_stream, Effect = "Allow", Resource = [aws_dynamodb_table.import_jobs.arn] },
  ]
  common_env = {
    NEPTUNE_ENDPOINT    = "https://${local.neptune_endpoint}:8182"
    NDB_GRAPH_URI_BASE  = "https://ontology-workbench.local" # DEFAULT_GRAPH_URI_BASE in infra/lib/constants.ts
    OPENSEARCH_ENDPOINT = local.opensearch_endpoint
    OSS_INDEX_PREFIX    = local.opensearch_collection_name
    BEDROCK_MODEL_ID    = var.bedrock_embed_model_id
    BEDROCK_REGION      = var.aws_region
    OSI_BUCKET_NAME     = aws_s3_bucket.osi.bucket
    IMPORT_QUEUE_URL    = aws_sqs_queue.import.url
    IMPORT_JOBS_TABLE   = aws_dynamodb_table.import_jobs.name
    # SMUS catalog access: metric validation and the import's dataset resolution.
    DATA_SOURCES_TABLE      = local.sources_table_name
    NAMESPACES_TABLE        = local.namespaces_table_name
    SMUS_DOMAIN_ID          = local.smus_domain_id
    PROJECT_ACCESS_ROLE_ARN = local.project_access_role_arn
    RRM_TABLE_NAME          = local.rrm_table_name
  }

  # The EvaluateMetrics SQL route on Athena, as the serve runtime runs it. Non-Lake-
  # Formation Glue tables need S3 reads on their data buckets; the federated catalogs are named
  # {prefix}{env}ds_* by the federation provisioner.
  data_buckets       = concat(["${local.name_prefix}-*"], compact([for b in var.metric_api_data_buckets : trimspace(b)]))
  federated_catalogs = "${replace(lower("${local.name_prefix}-"), "/[^a-z0-9]/", "")}ds_*"
  glue_databases     = concat([replace("${local.name_prefix}-*", "-", "_")], compact([for d in var.metric_api_glue_databases : trimspace(d)]))
  evaluate_statements = [
    {
      Action   = ["s3:GetObject", "s3:ListBucket", "s3:PutObject", "s3:GetBucketLocation", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts", "s3:DeleteObject"]
      Effect   = "Allow"
      Resource = ["arn:aws:s3:::${local.athena_results_bucket}", "arn:aws:s3:::${local.athena_results_bucket}/*"]
    },
    {
      Action   = ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"]
      Effect   = "Allow"
      Resource = flatten([for b in local.data_buckets : ["arn:aws:s3:::${b}", "arn:aws:s3:::${b}/*"]])
    },
    {
      Action   = ["athena:StartQueryExecution", "athena:StopQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:GetWorkGroup", "athena:GetDataCatalog"]
      Effect   = "Allow"
      Resource = ["arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/${local.name_prefix}-*", "arn:aws:athena:${var.aws_region}:${local.account_id}:datacatalog/*"]
    },
    {
      Action = ["glue:GetCatalog", "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions", "glue:GetUnfilteredTableMetadata", "glue:GetUnfilteredPartitionMetadata"]
      Effect = "Allow"
      # `default` is the database only, none of its tables.
      Resource = concat(
        [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/default",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog/${local.federated_catalogs}",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/${local.federated_catalogs}/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:table/${local.federated_catalogs}/*/*",
        ],
        flatten([for db in local.glue_databases : ["arn:aws:glue:${var.aws_region}:${local.account_id}:database/${db}", "arn:aws:glue:${var.aws_region}:${local.account_id}:table/${db}/*"]]),
      )
    },
    { Action = "lakeformation:GetDataAccess", Effect = "Allow", Resource = "*" },
  ]

  functions = {
    MetricApiFn = {
      role_path = "MetricApiFnServiceRole"
      policy    = "MetricApiFnServiceRoleDefaultPolicyE29A18C6"
      name      = "${local.name_prefix}-metric-api" # METRIC_API_FUNCTION_NAME: the api, mcp and namespace roots name it
      handler   = "coa_metrics.api.metric_api_handler.handler"
      # REST stays at API Gateway's 29 s; a direct invocation (serve's governed Tier 1, the MCP server) may take up to
      # METRIC_MCP_BUDGET_S, which this timeout leaves room to return in (infra/lib/utils/metric-timeouts.ts).
      timeout = var.metric_api_timeout_s
      memory  = var.metric_api_memory_mb # CPU-bound graph route: Lambda CPU scales with memory
      vpc     = true
      env = merge(
        local.common_env,
        {
          QUERY_INTEGRATION_TIMEOUT_S = tostring(var.query_integration_timeout_s)
          EVENTBRIDGE_BUS_NAME        = local.event_bus_name
          ALLOWED_ORIGIN              = local.allowed_origin
          ATHENA_OUTPUT_S3            = "s3://${local.athena_results_bucket}/"
          IDEMPOTENCY_TABLE           = local.idempotency_table
          # A namespace with no recorded workgroup queries in {prefix}-{env}-{namespace}.
          ATHENA_WORKGROUP_PREFIX = "${local.name_prefix}-"
        },
        # The longest a direct invocation may work, and the graph source's own ceiling above it.
        {
          METRIC_MCP_BUDGET_S           = tostring(local.metric_direct_budget_s)
          METRIC_GRAPH_SOURCE_TIMEOUT_S = tostring(coalesce(var.metric_graph_source_timeout_s, local.metric_direct_budget_s + 5))
        },
        local.graph_endpoint == null ? {} : { COA_GRAPH_NEPTUNE_ENDPOINT = "https://${local.graph_endpoint}:8182" },
        { COA_GRAPH_NEPTUNE_CLUSTERS = join(",", local.graph_clusters) },
        local.grant_env,
      )
      # The role's DefaultPolicy statements, in the CDK's order.
      statements = concat(
        [
          # grantIdempotencyTable in infra/lib/utils/idempotency.ts: CreateMetric / ImportOsi clientTokens.
          { Sid = "IdempotencyRecords", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"], Effect = "Allow", Resource = "${local.table_arn_base}/${local.idempotency_table}" },
          { Action = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"], Effect = "Allow", Resource = "${aws_s3_bucket.osi.arn}/*" },
          # The caller's allowedMetrics grant, read through the PrincipalIndex GSI only.
          { Action = "dynamodb:Query", Effect = "Allow", Resource = "${local.rrm_table_arn}/index/PrincipalIndex" },
          { Action = ["neptune-db:ReadDataViaQuery", "neptune-db:WriteDataViaQuery", "neptune-db:DeleteDataViaQuery"], Effect = "Allow", Resource = local.neptune_cluster_arn },
        ],
        [for s in [
          { Action = "neptune-db:ReadDataViaQuery", Condition = { StringEquals = { "neptune-db:QueryLanguage" = "Sparql" } }, Effect = "Allow", Resource = local.graph_cluster_arns },
          # Resolves a registered source's host to its resource id; describe authorizes cluster ARNs.
          {
            Action   = ["rds:DescribeDBClusters", "rds:DescribeDBClusterEndpoints"]
            Effect   = "Allow"
            Resource = ["arn:${local.partition}:rds:${var.aws_region}:${local.account_id}:cluster:*", "arn:${local.partition}:rds:${var.aws_region}:${local.account_id}:cluster-endpoint:*"]
          },
        ] : s if length(local.graph_cluster_arns) > 0],
        [
          { Action = "aoss:APIAccessAll", Effect = "Allow", Resource = local.opensearch_collection_arn },
          local.bedrock_invoke,
          { Action = "events:PutEvents", Effect = "Allow", Resource = "arn:aws:events:${var.aws_region}:${local.account_id}:event-bus/${local.event_bus_name}" },
        ],
        local.evaluate_statements,
        local.catalog_reads,
        [{ Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn }],
        local.import_jobs_read_write,
        [{ Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.import.arn }],
      )
    }
    ImportWorkerFn = {
      role_path = "ImportWorkerFnServiceRole"
      policy    = "ImportWorkerFnServiceRoleDefaultPolicy123BC1F8"
      name      = "${local.name_prefix}-metric-import-worker"
      handler   = "coa_metrics.api.import_worker.handler"
      timeout   = 900
      memory    = 512
      vpc       = true
      env = merge(
        local.common_env,
        {
          ROLES_TABLE_NAME = local.roles_table_name
          # Longer than the 15-minute timeout, so a timed-out owner cannot overlap a retry's writes.
          IMPORT_OFFSET_LEASE_SECONDS = "960"
        },
        local.grant_env,
      )
      statements = concat(
        [{ Action = local.sqs_consume, Effect = "Allow", Resource = aws_sqs_queue.import.arn }],
        local.import_jobs_read_write,
        [
          { Action = "dynamodb:GetItem", Effect = "Allow", Resource = [local.roles_table_arn] },
          { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.import.arn },
          # Re-reads the trusted job owner's grant through the PrincipalIndex only.
          { Action = "dynamodb:Query", Effect = "Allow", Resource = "${local.rrm_table_arn}/index/PrincipalIndex" },
          # Namespace-scoped import sources and checkpoints only.
          { Action = ["s3:GetObject", "s3:GetObjectVersion"], Effect = "Allow", Resource = "${aws_s3_bucket.osi.arn}/*/imports/*" },
          { Action = "s3:PutObject", Effect = "Allow", Resource = "${aws_s3_bucket.osi.arn}/*/imports/checkpoints/*" },
        ],
        local.catalog_reads,
        [
          { Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn },
          { Action = ["neptune-db:ReadDataViaQuery", "neptune-db:WriteDataViaQuery", "neptune-db:DeleteDataViaQuery", "neptune-db:connect"], Effect = "Allow", Resource = local.neptune_cluster_arn },
          { Action = "aoss:APIAccessAll", Effect = "Allow", Resource = local.opensearch_collection_arn },
          local.bedrock_invoke,
        ],
      )
    }
    # Outside the VPC: it only reaches SQS and DynamoDB, and must not share the worker's ENI
    # cold-start failure mode.
    ImportDlqRecoveryFn = {
      role_path = "ImportDlqRecoveryFnServiceRole"
      policy    = "ImportDlqRecoveryFnServiceRoleDefaultPolicy9E39F1DC"
      name      = "${local.name_prefix}-metric-import-dlq-recovery"
      handler   = "coa_metrics.api.import_dlq_handler.handler"
      timeout   = 30
      memory    = 256
      vpc       = false
      env = merge(
        {
          IMPORT_QUEUE_URL             = aws_sqs_queue.import.url
          IMPORT_JOBS_TABLE            = aws_dynamodb_table.import_jobs.name
          IMPORT_REDRIVE_DELAY_SECONDS = "60"
        },
      )
      statements = [
        { Action = local.sqs_consume, Effect = "Allow", Resource = aws_sqs_queue.import_dlq.arn },
        { Action = ["dynamodb:GetItem", "dynamodb:UpdateItem"], Effect = "Allow", Resource = aws_dynamodb_table.import_jobs.arn },
        { Action = local.sqs_send, Effect = "Allow", Resource = aws_sqs_queue.import.arn },
      ]
    }
  }

  lambda_assume_role = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

# The functions' roles. CloudFormation generates their names; Terraform generates the suffix after a
# prefix naming the stack and construct. The roles wait for the drain guard, as DependsOn on
# ImportOwnerFormat orders the metric API and worker after it in the CDK.
resource "aws_iam_role" "fn" {
  for_each           = local.functions
  name_prefix        = substr("${local.stack_name}-${each.value.role_path}", 0, 38)
  assume_role_policy = local.lambda_assume_role

  depends_on = [aws_lambda_invocation.import_owner_format]
}

# ManagedPolicyArns: basic execution, plus VPC access for a function in the VPC.
resource "aws_iam_role_policy_attachment" "fn" {
  for_each = merge([for k, f in local.functions : {
    for p in concat(["AWSLambdaBasicExecutionRole"], f.vpc ? ["AWSLambdaVPCAccessExecutionRole"] : []) : "${k}/${p}" => { role = k, policy = p }
  }]...)
  role       = aws_iam_role.fn[each.value.role].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.value.policy}"
}

resource "aws_iam_role_policy" "fn" {
  for_each = local.functions
  name     = each.value.policy
  role     = aws_iam_role.fn[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = each.value.statements })
}

# The log groups the metric filters read: the CDK's Custom::LogRetention (and its provider
# function) creates them, with no retention, and leaves them on delete; skip_destroy does the same.
resource "aws_cloudwatch_log_group" "fn" {
  for_each     = toset(["MetricApiFn", "ImportWorkerFn"])
  name         = "/aws/lambda/${local.functions[each.key].name}"
  skip_destroy = true
}

resource "aws_lambda_function" "fn" {
  for_each         = local.functions
  function_name    = each.value.name
  role             = aws_iam_role.fn[each.key].arn
  runtime          = "python3.12"
  handler          = each.value.handler
  filename         = "${local.zip_dir}/${each.key}.zip"
  source_code_hash = lookup(local.zip_hash, each.key, null)
  timeout          = each.value.timeout
  memory_size      = each.value.memory

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), each.key)
      error_message = local.zip_missing
    }
  }

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  dynamic "vpc_config" {
    for_each = each.value.vpc ? [1] : []
    content {
      subnet_ids         = local.private_subnet_ids
      security_group_ids = each.key == "MetricApiFn" ? [local.lambda_security_group, local.sparql_source_egress_security_group] : [local.lambda_security_group]
    }
  }

  environment {
    variables = merge(each.value.env, local.brand_env)
  }

  # CloudFormation creates the role and its policies first (DependsOn); Lambda needs the VPC access
  # policy to create the ENI. The log groups exist before the functions write to them.
  depends_on = [aws_iam_role_policy_attachment.fn, aws_iam_role_policy.fn, aws_cloudwatch_log_group.fn]
}

# SqsEventSource, batch size 1: each import message is one chunk; the DLQ's are redriven one by one.
resource "aws_lambda_event_source_mapping" "fn" {
  for_each         = { ImportWorkerFn = aws_sqs_queue.import.arn, ImportDlqRecoveryFn = aws_sqs_queue.import_dlq.arn }
  event_source_arn = each.value
  function_name    = aws_lambda_function.fn[each.key].function_name
  batch_size       = 1
}

# importDrainGuard: the Custom::MetricImportOwnerFormat resource refuses the owner-format upgrade
# while an admitted import is still IN_PROGRESS. Its handler is kept; aws_lambda_invocation
# replaces the provider framework and its function (dropped): it sends the Create event the
# framework sends, once (the properties never change, as in the CDK), and fails the apply if the
# handler refuses. The handler's Delete does nothing, so none is sent.

resource "aws_iam_role" "import_drain_check" {
  name_prefix        = substr("${local.stack_name}-ImportDrainCheckServiceRole", 0, 38)
  assume_role_policy = local.lambda_assume_role
}

resource "aws_iam_role_policy_attachment" "import_drain_check" {
  role       = aws_iam_role.import_drain_check.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "import_drain_check" {
  name = "ImportDrainCheckServiceRoleDefaultPolicyC33CAFE2"
  role = aws_iam_role.import_drain_check.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "dynamodb:Scan", Effect = "Allow", Resource = aws_dynamodb_table.import_jobs.arn }]
  })
}

# Code.fromAsset("infra/lib/lambdas/import-drain"): a plain directory, zipped as is.
data "archive_file" "import_drain_check" {
  type        = "zip"
  source_dir  = "${path.module}/../../infra/lib/lambdas/import-drain"
  output_path = "${path.module}/build/import-drain.zip"
}

# CloudFormation generates this function's name; Terraform requires one.
resource "aws_lambda_function" "import_drain_check" {
  function_name    = "${local.name_prefix}-metric-import-drain-check"
  role             = aws_iam_role.import_drain_check.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  filename         = data.archive_file.import_drain_check.output_path
  source_code_hash = data.archive_file.import_drain_check.output_base64sha256
  timeout          = 900

  environment {
    variables = local.brand_env
  }

  depends_on = [aws_iam_role_policy_attachment.import_drain_check, aws_iam_role_policy.import_drain_check]
}

resource "aws_lambda_invocation" "import_owner_format" {
  function_name = aws_lambda_function.import_drain_check.function_name
  input = jsonencode({
    RequestType       = "Create"
    LogicalResourceId = "ImportOwnerFormat"
    ResourceProperties = {
      Table  = aws_dynamodb_table.import_jobs.name
      Format = "groupsJson"
    }
  })
}

# OpenSearch Serverless needs a data access policy besides the IAM grant: every role granted
# aoss:APIAccessAll in this stack.
resource "aws_opensearchserverless_access_policy" "metric" {
  name = local.aoss_policy_name
  type = "data"
  policy = jsonencode([{
    Rules = [
      {
        ResourceType = "index"
        Resource     = ["index/${local.opensearch_collection_name}/*"]
        Permission   = ["aoss:CreateIndex", "aoss:UpdateIndex", "aoss:DescribeIndex", "aoss:ReadDocument", "aoss:WriteDocument"]
      },
      {
        ResourceType = "collection"
        Resource     = ["collection/${local.opensearch_collection_name}"]
        Permission   = ["aoss:CreateCollectionItems", "aoss:DescribeCollectionItems", "aoss:UpdateCollectionItems"]
      },
    ]
    Principal = [aws_iam_role.fn["MetricApiFn"].arn, aws_iam_role.fn["ImportWorkerFn"].arn]
  }])
}

# deny_bedrock: the DenyBedrock aspect (infra/lib/aspects/deny-bedrock.ts) appends two Deny
# statements to every role of the stack. They are the same for every role, so here they are one
# managed policy attached to each role; the CDK's scaffolding roles that also get them (the
# autoDeleteObjects, LogRetention and provider-framework roles) do not exist here.

locals {
  # embeddingArns: OPEN_EMBEDDING_MODEL_IDS through modelArns (an inference profile also covers its
  # foundation model).
  open_embedding_arns = [
    "arn:aws:bedrock:*:${local.account_id}:inference-profile/us.cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0",
  ]
  stack_roles = merge({ for k, r in aws_iam_role.fn : k => r.name }, { ImportDrainCheck = aws_iam_role.import_drain_check.name })
}

resource "aws_iam_policy" "deny_bedrock" {
  count       = var.deny_bedrock ? 1 : 0
  name_prefix = "${local.stack_name}-DenyBedrock-"
  description = "DenyBedrock aspect: no Bedrock but the open embedding models"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "DenyBedrockButEmbeddings", Effect = "Deny", Action = ["bedrock:*", "bedrock-agentcore:*"], NotResource = local.open_embedding_arns },
      { Sid = "DenyEmbeddingsButInvokeModel", Effect = "Deny", NotAction = "bedrock:InvokeModel", Resource = local.open_embedding_arns },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "deny_bedrock" {
  for_each   = toset(var.deny_bedrock ? ["MetricApiFn", "ImportWorkerFn", "ImportDlqRecoveryFn", "ImportDrainCheck"] : [])
  role       = local.stack_roles[each.key]
  policy_arn = aws_iam_policy.deny_bedrock[0].arn
}

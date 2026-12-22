# Api stack: the hand-maintained Terraform twin of infra/lib/stacks/services/api-stack.ts. This
# file holds the authorizer, the cache-invalidation stream handler with its DLQ, the 501 stub and
# their roles; api.tf the REST API built from the Smithy-generated OpenAPI specs, its stage,
# custom domain and WAF; monitoring.tf the alarms and dashboard; parameters.tf what later roots
# read. Apply it after network, eni-warm, authnz, auth, namespace, sources and ontology.
#
# Before `plan`: build the two Python zips (`node terraform/scripts/build-lambda-assets.mjs api`)
# and generate the OpenAPI specs (`scripts/smithy-generate.sh`), see ../README.md.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-api"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
  }

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  # allowedOrigin in infra/bin/app.ts: the UI custom domain, else "*" outside prod.
  allowed_origin = var.ui_domain != "" ? "https://${var.ui_domain}" : "*"

  zip_dir = "${path.module}/../build/api"
  # Read through fileset so `validate` (CI) passes without the zips; each function's precondition
  # fails `plan` until build-lambda-assets.mjs has built them.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/api: run `node terraform/scripts/build-lambda-assets.mjs api` before plan."

  private_subnet_ids     = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  lambda_security_group  = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value
  authorizer_sec_group   = data.aws_ssm_parameter.network["authorizer-security-group-id"].insecure_value
  roles_table_name       = data.aws_ssm_parameter.authnz["roles-table-name"].insecure_value
  roles_table_arn        = data.aws_ssm_parameter.authnz["roles-table-arn"].insecure_value
  roles_stream_arn       = data.aws_ssm_parameter.authnz["roles-table-stream-arn"].insecure_value
  rrm_table_name         = data.aws_ssm_parameter.authnz["resource-role-mappings-table-name"].insecure_value
  rrm_table_arn          = data.aws_ssm_parameter.authnz["resource-role-mappings-table-arn"].insecure_value
  rrm_stream_arn         = data.aws_ssm_parameter.authnz["resource-role-mappings-table-stream-arn"].insecure_value
  cache_table_name       = data.aws_ssm_parameter.authnz["cache-invalidation-table-name"].insecure_value
  cache_table_arn        = data.aws_ssm_parameter.authnz["cache-invalidation-table-arn"].insecure_value
  namespaces_table_name  = data.aws_ssm_parameter.cdk["namespace/namespaces-table-name"].insecure_value
  authorizer_name        = "${local.name_prefix}-authorizer"
  cache_invalidation_fn  = "${local.name_prefix}-cache-invalidation"
  not_implemented_fn     = "${local.name_prefix}-api-not-implemented"
  managed_policy_lambda  = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
  managed_policy_vpc     = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
  apigateway_assume_role = jsonencode({ Version = "2012-10-17", Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "apigateway.amazonaws.com" } }] })
  lambda_assume_role     = jsonencode({ Version = "2012-10-17", Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }] })

  # The action lists of the CDK's Table grants.
  ddb_read   = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"]
  ddb_rw     = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:BatchWriteItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"]
  ddb_stream = ["dynamodb:GetRecords", "dynamodb:GetShardIterator"]
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network and authnz stacks (published by those roots), and the
# SSM parameters the CDK reads at their CDK names (valueForStringParameter; the addDependency on
# auth and namespace in infra/bin/app.ts). The route handlers' parameters are in api.tf.

data "aws_ssm_parameter" "network" {
  for_each = toset(["private-subnet-ids", "lambda-security-group-id", "authorizer-security-group-id"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "authnz" {
  for_each = toset([
    "roles-table-name", "roles-table-arn", "roles-table-stream-arn",
    "resource-role-mappings-table-name", "resource-role-mappings-table-arn", "resource-role-mappings-table-stream-arn",
    "cache-invalidation-table-name", "cache-invalidation-table-arn",
  ])
  name = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset(["issuer", "userpool-client-id", "authentication-group-token-name", "namespace/namespaces-table-name"])
  name     = "${local.ssm_prefix}/${each.key}"
}

# ── Custom Lambda authorizer (AuthorizerFn) ─────────────────────────
# The default service role lambda.Function creates; CloudFormation generates its name.

resource "aws_iam_role" "authorizer_fn" {
  name_prefix        = substr("${local.stack_name}-AuthorizerFnServiceRole", 0, 38)
  assume_role_policy = local.lambda_assume_role
}

resource "aws_iam_role_policy_attachment" "authorizer_fn" {
  for_each   = toset([local.managed_policy_lambda, local.managed_policy_vpc])
  role       = aws_iam_role.authorizer_fn.name
  policy_arn = each.value
}

# grantReadData on the three authnz tables, then the GetItem of the ARCHIVED mutation guard.
resource "aws_iam_role_policy" "authorizer_fn" {
  name = "AuthorizerFnServiceRoleDefaultPolicy7504E436"
  role = aws_iam_role.authorizer_fn.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Action = local.ddb_read, Effect = "Allow", Resource = [local.roles_table_arn] },
      { Action = local.ddb_stream, Effect = "Allow", Resource = [local.roles_table_arn] },
      { Action = local.ddb_read, Effect = "Allow", Resource = [local.rrm_table_arn, "${local.rrm_table_arn}/index/*"] },
      { Action = local.ddb_stream, Effect = "Allow", Resource = [local.rrm_table_arn, "${local.rrm_table_arn}/index/*"] },
      { Action = local.ddb_read, Effect = "Allow", Resource = [local.cache_table_arn] },
      { Action = local.ddb_stream, Effect = "Allow", Resource = [local.cache_table_arn] },
      { Action = "dynamodb:GetItem", Effect = "Allow", Resource = "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.namespaces_table_name}" },
    ]
  })
}

resource "aws_lambda_function" "authorizer" {
  function_name    = local.authorizer_name
  role             = aws_iam_role.authorizer_fn.arn
  runtime          = "python3.12"
  handler          = "coa_control_plane.authorization.handler.handler"
  filename         = "${local.zip_dir}/AuthorizerFn.zip"
  source_code_hash = lookup(local.zip_hash, "AuthorizerFn", null)
  timeout          = 10
  memory_size      = 256

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.authorizer_sec_group]
  }

  # JWKS_URI is absent: infra/bin/app.ts passes no jwksUri.
  environment {
    variables = merge({
      JWKS_ISSUER                       = data.aws_ssm_parameter.cdk["issuer"].insecure_value
      CLIENT_ID                         = data.aws_ssm_parameter.cdk["userpool-client-id"].insecure_value
      GROUP_CLAIM_NAME                  = data.aws_ssm_parameter.cdk["authentication-group-token-name"].insecure_value
      ROLES_TABLE_NAME                  = local.roles_table_name
      RESOURCE_ROLE_MAPPINGS_TABLE_NAME = local.rrm_table_name
      CACHE_INVALIDATION_TABLE_NAME     = local.cache_table_name
      NAMESPACES_TABLE_NAME             = local.namespaces_table_name
    }, local.brand_env)
  }

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "AuthorizerFn")
      error_message = local.zip_missing
    }
  }

  depends_on = [aws_iam_role_policy.authorizer_fn, aws_iam_role_policy_attachment.authorizer_fn]
}

# ── Cache invalidation stream handler (CacheInvalidationFn) ────────

resource "aws_iam_role" "cache_invalidation_fn" {
  name_prefix        = substr("${local.stack_name}-CacheInvalidationFnServiceRole", 0, 38)
  assume_role_policy = local.lambda_assume_role
}

resource "aws_iam_role_policy_attachment" "cache_invalidation_fn" {
  for_each   = toset([local.managed_policy_lambda, local.managed_policy_vpc])
  role       = aws_iam_role.cache_invalidation_fn.name
  policy_arn = each.value
}

# grantReadWriteData on the cache table, the DLQ send of the SqsDlq, and the stream reads the two
# DynamoEventSources add.
resource "aws_iam_role_policy" "cache_invalidation_fn" {
  name = "CacheInvalidationFnServiceRoleDefaultPolicy1BE3E23E"
  role = aws_iam_role.cache_invalidation_fn.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Action = local.ddb_rw, Effect = "Allow", Resource = [local.cache_table_arn] },
      { Action = local.ddb_stream, Effect = "Allow", Resource = [local.cache_table_arn] },
      { Action = ["sqs:SendMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"], Effect = "Allow", Resource = aws_sqs_queue.cache_invalidation_dlq.arn },
      { Action = "dynamodb:ListStreams", Effect = "Allow", Resource = "*" },
      { Action = ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator"], Effect = "Allow", Resource = local.roles_stream_arn },
      { Action = ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator"], Effect = "Allow", Resource = local.rrm_stream_arn },
    ]
  })
}

# The function's log group, which the CDK's Custom::LogRetention (logRetention ONE_MONTH, and its
# provider function) creates with a 30-day retention and leaves on delete; skip_destroy does the same.
resource "aws_cloudwatch_log_group" "cache_invalidation_fn" {
  name              = "/aws/lambda/${local.cache_invalidation_fn}"
  retention_in_days = 30
  skip_destroy      = true
}

resource "aws_lambda_function" "cache_invalidation" {
  function_name    = local.cache_invalidation_fn
  role             = aws_iam_role.cache_invalidation_fn.arn
  runtime          = "python3.12"
  handler          = "coa_control_plane.authorization.stream_handler.handler"
  filename         = "${local.zip_dir}/CacheInvalidationFn.zip"
  source_code_hash = lookup(local.zip_hash, "CacheInvalidationFn", null)
  timeout          = 10
  memory_size      = 128

  # The authorizer's subnets on the shared Lambda group: DynamoDB is reached over the gateway endpoint.
  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({ CACHE_INVALIDATION_TABLE_NAME = local.cache_table_name }, local.brand_env)
  }

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "CacheInvalidationFn")
      error_message = local.zip_missing
    }
  }

  depends_on = [aws_iam_role_policy.cache_invalidation_fn, aws_iam_role_policy_attachment.cache_invalidation_fn, aws_cloudwatch_log_group.cache_invalidation_fn]
}

# A record still failing at the end of the 24 h stream retention is parked here for replay.
# max_message_size: the CDK leaves MaximumMessageSize unset (SQS default 1 MiB); the aws provider
# would otherwise send 256 KiB.
resource "aws_sqs_queue" "cache_invalidation_dlq" {
  name                      = "${local.name_prefix}-cache-invalidation-dlq"
  message_retention_seconds = 1209600
  max_message_size          = 1048576
  sqs_managed_sse_enabled   = true
}

# enforceSSL: deny any request without TLS.
resource "aws_sqs_queue_policy" "cache_invalidation_dlq" {
  queue_url = aws_sqs_queue.cache_invalidation_dlq.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sqs:*"
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
      Effect    = "Deny"
      Principal = { AWS = "*" }
      Resource  = aws_sqs_queue.cache_invalidation_dlq.arn
    }]
  })
}

# The two DynamoEventSources (Roles and ResourceRoleMappings streams): retry until the record ages
# out (-1), then the DLQ.
resource "aws_lambda_event_source_mapping" "cache_invalidation" {
  for_each = {
    roles                  = local.roles_stream_arn
    resource_role_mappings = local.rrm_stream_arn
  }

  function_name                      = aws_lambda_function.cache_invalidation.function_name
  event_source_arn                   = each.value
  starting_position                  = "LATEST"
  batch_size                         = 10
  maximum_batching_window_in_seconds = 5
  maximum_retry_attempts             = -1

  destination_config {
    on_failure {
      destination_arn = aws_sqs_queue.cache_invalidation_dlq.arn
    }
  }
}

# ── 501 stub for unmapped paths (NotImplementedFn, Code.fromInline) ─

data "archive_file" "not_implemented" {
  type        = "zip"
  output_path = "${path.module}/build/not-implemented.zip"

  source {
    # It writes the CORS origin and the security headers itself, as every Lambda behind the API does, so
    # a browser can read its answer (jsonencode sorts the names, as the stack does).
    content  = "import json\ndef handler(event, context):\n    return {\"statusCode\": 501, \"headers\": ${jsonencode(merge({ "Access-Control-Allow-Origin" = local.allowed_origin, "Content-Type" = "application/json" }, local.security_header_values))}, \"body\": json.dumps({\"message\": \"Not implemented\"})}"
    filename = "index.py"
  }
}

resource "aws_iam_role" "not_implemented_fn" {
  name_prefix        = substr("${local.stack_name}-NotImplementedFnServiceRole", 0, 38)
  assume_role_policy = local.lambda_assume_role
}

resource "aws_iam_role_policy_attachment" "not_implemented_fn" {
  role       = aws_iam_role.not_implemented_fn.name
  policy_arn = local.managed_policy_lambda
}

resource "aws_lambda_function" "not_implemented" {
  function_name    = local.not_implemented_fn
  role             = aws_iam_role.not_implemented_fn.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  filename         = data.archive_file.not_implemented.output_path
  source_code_hash = data.archive_file.not_implemented.output_base64sha256
  timeout          = 5

  environment {
    variables = local.brand_env
  }

  depends_on = [aws_iam_role_policy_attachment.not_implemented_fn]
}

# deny_bedrock: the DenyBedrock aspect (infra/lib/aspects/deny-bedrock.ts) appends two Deny
# statements to every role's DefaultPolicy (creating one where the role has none). They are the
# same for every role, so here they are one managed policy attached to each role, as in sources.

locals {
  # embeddingArns: OPEN_EMBEDDING_MODEL_IDS through modelArns.
  open_embedding_arns = [
    "arn:aws:bedrock:*:${local.account_id}:inference-profile/us.cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0",
  ]

  stack_roles = merge(
    {
      authorizer_fn         = aws_iam_role.authorizer_fn.name
      cache_invalidation_fn = aws_iam_role.cache_invalidation_fn.name
      not_implemented_fn    = aws_iam_role.not_implemented_fn.name
      authorizer_invoke     = aws_iam_role.authorizer_invoke.name
    },
    { for r in aws_iam_role.integration : "integration" => r.name },
    { for r in aws_iam_role.cloudwatch : "cloudwatch" => r.name },
  )
  stack_role_keys = concat(
    ["authorizer_fn", "cache_invalidation_fn", "not_implemented_fn", "authorizer_invoke"],
    length(local.identity_consumer_arns) > 0 ? ["integration"] : [],
    var.api_gateway_cloudwatch_role ? ["cloudwatch"] : [],
  )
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
  for_each   = toset(var.deny_bedrock ? local.stack_role_keys : [])
  role       = local.stack_roles[each.key]
  policy_arn = aws_iam_policy.deny_bedrock[0].arn
}

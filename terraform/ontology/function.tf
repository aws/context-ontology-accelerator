# The API proxy function (ApiProxyFn): forwards API Gateway requests to the ECS service through its
# Cloud Map name. Its bundlePython code is built by the CDK (build-lambda-assets.mjs).

locals {
  zip_dir = "${path.module}/../build/ontology"
  # Read through fileset so `validate` (CI) passes without the zip; the function's precondition
  # fails `plan` until build-lambda-assets.mjs has built it.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/ontology: run `node terraform/scripts/build-lambda-assets.mjs ontology` before plan."

  # ONTOLOGY_API_PROXY_FUNCTION_NAME in ontology-stack.ts; the mcp stack builds the same name.
  api_proxy_function_name = "${local.name_prefix}-ontology-api-proxy"
}

resource "aws_iam_role" "api_proxy" {
  name_prefix = substr("${local.stack_name}-ApiProxyFnServiceRole", 0, 38)
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

# ManagedPolicyArns of the role: basic execution, plus VPC access because the function is in the VPC.
resource "aws_iam_role_policy_attachment" "api_proxy" {
  for_each   = toset(["AWSLambdaBasicExecutionRole", "AWSLambdaVPCAccessExecutionRole"])
  role       = aws_iam_role.api_proxy.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.key}"
}

# The addToRolePolicy statements of ontology-stack.ts and grantIdempotencyTable, in order.
resource "aws_iam_role_policy" "api_proxy" {
  name = "ApiProxyFnServiceRoleDefaultPolicy54E11A77"
  role = aws_iam_role.api_proxy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # The caller's allowedMetrics grant, read through the PrincipalIndex GSI only.
      { Action = "dynamodb:Query", Effect = "Allow", Resource = "${local.rrm_table_arn}/index/PrincipalIndex" },
      # grantIdempotencyTable in infra/lib/utils/idempotency.ts: StartInduction's clientToken records.
      {
        Sid      = "IdempotencyRecords"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
        Effect   = "Allow"
        Resource = "${local.table_arn_base}/${local.idempotency_table}"
      },
      { Sid = "HealthCheckDescribeSourcesTable", Action = "dynamodb:DescribeTable", Effect = "Allow", Resource = local.sources_table_arn },
      { Action = ["neptune-db:ReadDataViaQuery", "neptune-db:GetQueryStatus"], Effect = "Allow", Resource = local.neptune_cluster_arn },
      # BatchGetCollection has no resource type: a read-only control-plane call.
      { Sid = "HealthCheckBatchGetCollection", Action = "aoss:BatchGetCollection", Effect = "Allow", Resource = "*" },
    ]
  })
}

# The function's log group, which the CDK's Custom::LogRetention (and its provider function)
# creates for the metric filter, with no retention, and leaves on delete; skip_destroy does the same.
resource "aws_cloudwatch_log_group" "api_proxy" {
  name         = "/aws/lambda/${local.api_proxy_function_name}"
  skip_destroy = true
}

resource "aws_lambda_function" "api_proxy" {
  function_name    = local.api_proxy_function_name
  role             = aws_iam_role.api_proxy.arn
  runtime          = "python3.12"
  handler          = "coa_ontology.api_proxy_handler.handler"
  filename         = "${local.zip_dir}/ApiProxyFn.zip"
  source_code_hash = lookup(local.zip_hash, "ApiProxyFn", null)
  timeout          = 60
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "ApiProxyFn")
      error_message = local.zip_missing
    }
  }

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      # The FQDN: Lambda's resolver has no Cloud Map search domain.
      ONTOLOGY_ENGINE_ENDPOINT = local.endpoint
      SOURCES_TABLE            = local.sources_table_name
      NEPTUNE_ENDPOINT         = local.neptune_endpoint
      OPENSEARCH_ENDPOINT      = local.opensearch_endpoint
      ALLOWED_ORIGIN           = local.allowed_origin
      RRM_TABLE_NAME           = local.rrm_table_name
      IDEMPOTENCY_TABLE        = local.idempotency_table
    }, local.brand_env)
  }

  # CloudFormation creates the role and its policies first (DependsOn); Lambda needs the VPC access
  # policy to create the ENI. The log group exists before the function writes to it.
  depends_on = [aws_iam_role_policy_attachment.api_proxy, aws_iam_role_policy.api_proxy, aws_cloudwatch_log_group.api_proxy]
}

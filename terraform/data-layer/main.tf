# Data layer stack: the hand-maintained Terraform twin of
# infra/lib/stacks/services/data-layer-stack.ts, the runtime query and retrieval API function, a thin
# adapter to the Context Manager on AgentCore Runtime. The CDK app builds the stack only with the
# serve stack (withServe in infra/bin/app.ts: the playground on, or `-c serve=true`); apply this root
# only then, after network, serve, ontology, api, eni-warm and, with the playground on, mcp (the
# addDependency calls in infra/bin/app.ts).
#
# The function's code is built by the CDK: run `node terraform/scripts/build-lambda-assets.mjs
# data-layer` before `plan` (see ../README.md).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-data-layer"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  # SCLStack's tags; the stack adds no Component tag.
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

  private_subnet_ids    = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  lambda_security_group = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value

  runtime_arn = data.aws_ssm_parameter.cdk["serve/runtime-arn"].insecure_value
  # DescribeSchema proxies straight to the ontology-engine API proxy, as MCP's describe_schema does.
  ontology_proxy_lambda_arn = data.aws_ssm_parameter.cdk["ontology-engine/api-fn-arn"].insecure_value

  zip_dir = "${path.module}/../build/data-layer"
  # Read through fileset so `validate` (CI) passes without the zip; the function's precondition
  # fails `plan` until build-lambda-assets.mjs has built it.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/data-layer: run `node terraform/scripts/build-lambda-assets.mjs data-layer` before plan."
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network stack (published by that root), and the SSM parameters
# the CDK reads at their CDK names (valueForStringParameter; the addDependency on serve and ontology
# in infra/bin/app.ts).

data "aws_ssm_parameter" "network" {
  for_each = toset(["private-subnet-ids", "lambda-security-group-id"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset(["serve/runtime-arn", "ontology-engine/api-fn-arn"])
  name     = "${local.ssm_prefix}/${each.key}"
}

# The function's role. CloudFormation generates its name; Terraform generates the suffix after a
# prefix naming the stack and construct.
resource "aws_iam_role" "api" {
  name_prefix = substr("${local.stack_name}-DataLayerApiFnServiceRole", 0, 38)
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

# ManagedPolicyArns of the role: basic execution, plus VPC access because the function is in the VPC.
resource "aws_iam_role_policy_attachment" "api" {
  for_each   = toset(["AWSLambdaBasicExecutionRole", "AWSLambdaVPCAccessExecutionRole"])
  role       = aws_iam_role.api.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.key}"
}

# The addToRolePolicy statements of data-layer-stack.ts, in order.
resource "aws_iam_role_policy" "api" {
  name = "DataLayerApiFnServiceRoleDefaultPolicy71497452"
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # The invocation targets runtime/{id}/runtime-endpoint/{qualifier}, hence the wildcard suffix.
      { Action = "bedrock-agentcore:InvokeAgentRuntime", Effect = "Allow", Resource = [local.runtime_arn, "${local.runtime_arn}/*"] },
      # Schema queries skip the Context Manager: a pure read on the ontology API proxy.
      { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = local.ontology_proxy_lambda_arn },
    ]
  })
}

resource "aws_lambda_function" "api" {
  # The api root routes to this name (identity_consumers in api/api.tf): keep it.
  function_name    = "${local.name_prefix}-data-layer-api"
  role             = aws_iam_role.api.arn
  runtime          = "python3.12"
  handler          = "coa_data_layer.handler.handler"
  filename         = "${local.zip_dir}/DataLayerApiFn.zip"
  source_code_hash = lookup(local.zip_hash, "DataLayerApiFn", null)
  timeout          = var.query_integration_timeout_s + 1 # data-layer-stack.ts: the integration budget and a second to return
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "DataLayerApiFn")
      error_message = local.zip_missing
    }
  }

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets (AgentCore Runtime needs
  # VPC connectivity).
  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge(
      {
        QUERY_INTEGRATION_TIMEOUT_S = tostring(var.query_integration_timeout_s)
        AGENTCORE_RUNTIME_ARN       = local.runtime_arn
        ONTOLOGY_PROXY_LAMBDA_ARN   = local.ontology_proxy_lambda_arn
        ALLOWED_ORIGIN              = local.allowed_origin
      },
      local.brand_env,
    )
  }

  # CloudFormation creates the role and its policy first (DependsOn); Lambda needs the VPC access
  # policy to create the ENI.
  depends_on = [aws_iam_role_policy_attachment.api, aws_iam_role_policy.api]
}

# deny_bedrock: the DenyBedrock aspect (infra/lib/aspects/deny-bedrock.ts) appends two Deny
# statements to the role's DefaultPolicy; here they are one managed policy attached to it, as in
# the other roots.
locals {
  # embeddingArns: OPEN_EMBEDDING_MODEL_IDS through modelArns (an inference profile also covers its
  # foundation model).
  open_embedding_arns = [
    "arn:aws:bedrock:*:${local.account_id}:inference-profile/us.cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0",
  ]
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
  count      = var.deny_bedrock ? 1 : 0
  role       = aws_iam_role.api.name
  policy_arn = aws_iam_policy.deny_bedrock[0].arn
}

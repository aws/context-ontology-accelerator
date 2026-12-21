# MCP stack: the hand-maintained Terraform twin of infra/lib/stacks/services/mcp-stack.ts (the MCP
# server on Bedrock AgentCore Runtime, its security group and execution role, and the SSM
# parameters in parameters.tf), pre-built image mode only. The CDK app builds the stack only with
# the serve stack and the playground on (`serve && playground` in infra/bin/app.ts), so apply this
# root only with the playground on. Apply it after network, authnz, auth, namespace and serve, and
# before the metric-service, data-layer and web stacks.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-mcp"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "mcp"
  }

  # runtimeName: prefixed("mcp-server") with "-" replaced by "_", as AgentCore names require.
  runtime_name = replace("${local.name_prefix}-mcp-server", "-", "_")

  vpc_id                   = data.aws_ssm_parameter.network["vpc-id"].insecure_value
  private_subnet_ids       = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  roles_table_arn          = data.aws_ssm_parameter.authnz["roles-table-arn"].insecure_value
  rrm_table_arn            = data.aws_ssm_parameter.authnz["resource-role-mappings-table-arn"].insecure_value
  issuer                   = data.aws_ssm_parameter.cdk["issuer"].insecure_value
  mcp_client_id            = data.aws_ssm_parameter.cdk["mcp-client-id"].insecure_value
  namespace_api_lambda_arn = data.aws_ssm_parameter.cdk["namespace/api-fn-arn"].insecure_value
  namespaces_table         = data.aws_ssm_parameter.namespaces_table.insecure_value
  namespaces_arn           = "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.namespaces_table}"

  # prefixedLambdaArn of METRIC_API_FUNCTION_NAME and ONTOLOGY_API_PROXY_FUNCTION_NAME: built from
  # the fixed names, so this stack needs no dependency on the metric-service and ontology stacks.
  metric_service_lambda_arn = "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-metric-api"
  ontology_proxy_lambda_arn = "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-ontology-api-proxy"

  # parseEcrImageUri in infra/lib/utils/ecr-utils.ts: account and region from the host, the
  # repository up to the last ":" of the rest.
  image_host         = split("/", var.context_manager_image_uri)[0]
  image_ref          = trimprefix(var.context_manager_image_uri, "${local.image_host}/")
  image_repository   = strcontains(local.image_ref, ":") ? join(":", slice(split(":", local.image_ref), 0, length(split(":", local.image_ref)) - 1)) : local.image_ref
  ecr_repository_arn = "arn:aws:ecr:${split(".", local.image_host)[3]}:${split(".", local.image_host)[0]}:repository/${local.image_repository}"
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network and authnz stacks (published by those roots), and the
# SSM parameters the CDK reads at their CDK names (valueForStringParameter; the addDependency on
# serve, auth and namespace in infra/bin/app.ts).

data "aws_ssm_parameter" "network" {
  for_each = toset(["vpc-id", "private-subnet-ids"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "authnz" {
  for_each = toset(["roles-table-name", "roles-table-arn", "resource-role-mappings-table-name", "resource-role-mappings-table-arn"])
  name     = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset(["serve/runtime-arn", "namespace/api-fn-arn", "issuer", "mcp-client-id", "authentication-group-token-name"])
  name     = "${local.ssm_prefix}/${each.key}"
}

# The mutating metric tools' non-ACTIVE guard.
data "aws_ssm_parameter" "namespaces_table" {
  name = "${local.ssm_prefix}/namespace/namespaces-table-name"
}

# The runtime's security group (McpSG), HTTPS out only, its egress rules inline as in the CDK
# template.
#
# retainAgentCoreSecurityGroup (infra/lib/utils/agentcore-teardown.ts): the CDK retains the group,
# replacement included, because the runtime's ENIs hold it for hours after the runtime is gone;
# prevent_destroy keeps Terraform from trying. See ../README.md for the teardown.
resource "aws_security_group" "mcp" {
  name_prefix = "${local.stack_name}-McpSG-"
  description = "AgentCore Runtime - MCP Server (thin proxy)"
  vpc_id      = local.vpc_id

  egress {
    description = "HTTPS to VPC endpoints and AgentCore invocations API"
    cidr_blocks = ["0.0.0.0/0"]
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
  }

  tags = { "${var.resource_prefix}:teardown" = "delete-after-eni-release" }

  lifecycle {
    prevent_destroy = true
  }
}

# AgentCore Runtime (the bedrockagentcore.Runtime L2) and the execution role the L2 creates.
# CloudFormation generates the role name; Terraform generates the suffix after a prefix naming the
# stack and construct.

resource "aws_iam_role" "runtime" {
  name_prefix          = substr("${local.stack_name}-McpRuntimeExecutionRole", 0, 38)
  description          = "Execution role for Bedrock Agent Core Runtime"
  max_session_duration = 28800
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:bedrock-agentcore:${var.aws_region}:${local.account_id}:runtime/${local.runtime_name}*" }
      }
      Effect    = "Allow"
      Principal = { Service = "bedrock-agentcore.amazonaws.com" }
    }]
  })
}

locals {
  logs_arn          = "arn:${local.partition}:logs:${var.aws_region}:${local.account_id}:log-group"
  workload_identity = "arn:${local.partition}:bedrock-agentcore:${var.aws_region}:${local.account_id}:workload-identity-directory/default"

  # OPEN_EMBEDDING_MODEL_IDS through modelArns in infra/lib/aspects/deny-bedrock.ts (an inference
  # profile also covers its foundation model).
  open_embedding_arns = [
    "arn:aws:bedrock:*:${local.account_id}:inference-profile/us.cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0",
  ]

  # The statements of the role's DefaultPolicy: the L2's own, then mcp-stack.ts's in order, then
  # the DenyBedrock aspect's.
  runtime_statements = concat(
    [
      { Sid = "LogGroupAccess", Action = ["logs:DescribeLogStreams", "logs:CreateLogGroup"], Effect = "Allow", Resource = "${local.logs_arn}:/aws/bedrock-agentcore/runtimes/*" },
      { Sid = "DescribeLogGroups", Action = "logs:DescribeLogGroups", Effect = "Allow", Resource = "${local.logs_arn}:*" },
      { Sid = "LogStreamAccess", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Effect = "Allow", Resource = "${local.logs_arn}:/aws/bedrock-agentcore/runtimes/*:log-stream:*" },
      { Sid = "XRayAccess", Action = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"], Effect = "Allow", Resource = "*" },
      { Sid = "CloudWatchMetrics", Action = "cloudwatch:PutMetricData", Condition = { StringEquals = { "cloudwatch:namespace" = "bedrock-agentcore" } }, Effect = "Allow", Resource = "*" },
      {
        Sid      = "GetAgentAccessToken"
        Action   = ["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT", "bedrock-agentcore:GetWorkloadAccessTokenForUserId"]
        Effect   = "Allow"
        Resource = [local.workload_identity, "${local.workload_identity}/workload-identity/*"]
      },
      { Action = "ecr:GetAuthorizationToken", Effect = "Allow", Resource = "*" },
      # The pull grant on the pre-built image's repository.
      { Action = ["ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage", "ecr:BatchCheckLayerAvailability"], Effect = "Allow", Resource = local.ecr_repository_arn },
      { Action = "ssm:GetParameter", Effect = "Allow", Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/*" },
      # Execution tools forward to the Context Manager through the AgentCore invocations API.
      { Action = ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:InvokeAgentRuntimeForUser"], Effect = "Allow", Resource = "arn:aws:bedrock-agentcore:${var.aws_region}:${local.account_id}:runtime/*" },
      { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = [local.namespace_api_lambda_arn, local.metric_service_lambda_arn, local.ontology_proxy_lambda_arn] },
    ],
    [{ Action = "dynamodb:GetItem", Effect = "Allow", Resource = local.namespaces_arn }],
    [{ Action = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:BatchGetItem"], Effect = "Allow", Resource = [local.roles_table_arn, local.rrm_table_arn, "${local.rrm_table_arn}/index/*"] }],
    [for s in [
      { Sid = "DenyBedrockButEmbeddings", Action = ["bedrock:*", "bedrock-agentcore:*"], Effect = "Deny", NotResource = local.open_embedding_arns },
      { Sid = "DenyEmbeddingsButInvokeModel", NotAction = "bedrock:InvokeModel", Effect = "Deny", Resource = local.open_embedding_arns },
    ] : s if var.deny_bedrock],
  )
}

resource "aws_iam_role_policy" "runtime" {
  name   = "McpRuntimeExecutionRoleDefaultPolicyF4958645"
  role   = aws_iam_role.runtime.id
  policy = jsonencode({ Version = "2012-10-17", Statement = local.runtime_statements })
}

resource "aws_bedrockagentcore_agent_runtime" "mcp" {
  agent_runtime_name = local.runtime_name
  description        = "MCP Server - protocol adapter with PKCE auth, forwards execution to Context Manager"
  role_arn           = aws_iam_role.runtime.arn

  # AgentRuntimeArtifact.fromImageUri.
  agent_runtime_artifact {
    container_configuration {
      container_uri = var.context_manager_image_uri
    }
  }

  # RuntimeAuthorizerConfiguration.usingJWT: no allowed clients (ID tokens carry no client_id); the
  # audience is the MCP client only, matching JWT_CLIENT_ID, which the server checks again.
  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url    = "${local.issuer}/.well-known/openid-configuration"
      allowed_audience = [local.mcp_client_id]
    }
  }

  # RuntimeNetworkConfiguration.usingVpc on agentCoreSupportedSubnets: the network root pins the
  # VPC to the AgentCore-supported AZs, so every private subnet passes that filter.
  network_configuration {
    network_mode = "VPC"
    network_mode_config {
      security_groups = [aws_security_group.mcp.id]
      subnets         = local.private_subnet_ids
    }
  }

  protocol_configuration {
    server_protocol = "MCP"
  }

  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  environment_variables = merge(
    # brandEnv in infra/lib/utils/brand-env.ts, which the stack spreads into the environment.
    {
      GRAPH_BASE_URI      = var.graph_base_uri
      EVENT_SOURCE_PREFIX = local.event_prefix
    },
    {
      ENVIRONMENT               = var.env
      SSM_PREFIX                = local.ssm_prefix
      LOG_LEVEL                 = "INFO"
      AWS_REGION                = var.aws_region
      ROLES_TABLE_NAME          = data.aws_ssm_parameter.authnz["roles-table-name"].insecure_value
      RRM_TABLE_NAME            = data.aws_ssm_parameter.authnz["resource-role-mappings-table-name"].insecure_value
      GROUP_CLAIM_NAME          = data.aws_ssm_parameter.cdk["authentication-group-token-name"].insecure_value
      CM_RUNTIME_ARN            = data.aws_ssm_parameter.cdk["serve/runtime-arn"].insecure_value
      NAMESPACE_API_LAMBDA_ARN  = local.namespace_api_lambda_arn
      METRIC_SERVICE_LAMBDA_ARN = local.metric_service_lambda_arn
      ONTOLOGY_PROXY_LAMBDA_ARN = local.ontology_proxy_lambda_arn
      SCL_MCP_MODE              = "true"
      SCL_MCP_HOST              = "0.0.0.0"
      SCL_AUTH_ENABLED          = "true"
      JWT_ISSUER_URL            = local.issuer
      JWT_CLIENT_ID             = local.mcp_client_id
      NAMESPACES_TABLE_NAME     = local.namespaces_table
      # The metric API function's own timeout (metric_api_timeout_s, metric-timeouts.ts) plus 5, so its answer or its
      # typed refusal arrives before this client gives up.
      METRIC_LAMBDA_INVOKE_TIMEOUT_S = tostring(var.metric_api_timeout_s + 5)
    },
    # How long the MCP server waits for Context Manager: over serve's request cap (resolve_timeout_s, 200 s).
    { CM_INVOKE_TIMEOUT_S = tostring(var.mcp_cm_invoke_timeout_s) },
    # Set only with the opt-in, as the CDK does: absent, the write tools are not registered.
    var.mcp_metric_write_tools ? { MCP_METRIC_WRITE_TOOLS_ENABLED = "true" } : {},
  )

  # CloudFormation creates the role and its policy first (DependsOn).
  depends_on = [aws_iam_role_policy.runtime]
}

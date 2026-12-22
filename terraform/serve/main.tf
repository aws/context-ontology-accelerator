# Serve stack: the hand-maintained Terraform twin of infra/lib/stacks/services/serve-stack.ts (the
# Context Manager on Bedrock AgentCore Runtime, its SessionMemory, security group and roles, the
# session metadata table, the AOSS search proxy function in function.tf and the SSM parameters in
# parameters.tf), pre-built image mode only. The CDK app builds the stack only with the
# playground on, or with `-c serve=true` and the playground off (withServe in infra/bin/app.ts).
# Apply it after network, eni-warm, auth, storage, authnz, vkg and namespace.
#
# The proxy function's code is built by the CDK: run `node terraform/scripts/build-lambda-assets.mjs
# serve` before `plan` (see ../README.md).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-serve"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "serve"
  }

  # brandEnv in infra/lib/utils/brand-env.ts: the BrandEnvAspect adds it to the function, and the
  # stack spreads it into the runtime's environment.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  # prefixedLambdaArn(METRIC_API_FUNCTION_NAME) in infra/lib/context.ts: the metric API function, by its fixed name, as the mcp root
  # builds it. Serve invokes it directly and holds lambda:InvokeFunction on it alone.
  metric_service_lambda_arn = "arn:${local.partition}:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-metric-api"

  # agentRuntimeName with "-" replaced by "_", as AgentCore names require.
  runtime_name = replace("${local.name_prefix}-context-manager", "-", "_")
  memory_name  = "${local.runtime_name}_memory"

  vpc_id                = data.aws_ssm_parameter.network["vpc-id"].insecure_value
  vpc_cidr              = data.aws_ssm_parameter.network["vpc-cidr"].insecure_value
  private_subnet_ids    = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  lambda_security_group = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value

  neptune_endpoint     = data.aws_ssm_parameter.storage["neptune-cluster-endpoint"].insecure_value
  neptune_cluster_arn  = "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${data.aws_ssm_parameter.storage["neptune-cluster-resource-id"].insecure_value}/*"
  ontology_bucket_arn  = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-arn"].insecure_value
  ontology_bucket_name = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-name"].insecure_value
  athena_results       = data.aws_ssm_parameter.cdk["query/athena-results-bucket"].insecure_value
  roles_table_name     = data.aws_ssm_parameter.authnz["roles-table-name"].insecure_value
  roles_table_arn      = data.aws_ssm_parameter.authnz["roles-table-arn"].insecure_value
  rrm_table_name       = data.aws_ssm_parameter.authnz["resource-role-mappings-table-name"].insecure_value
  rrm_table_arn        = data.aws_ssm_parameter.authnz["resource-role-mappings-table-arn"].insecure_value
  opensearch_endpoint  = data.aws_ssm_parameter.cdk["opensearch/endpoint"].insecure_value
  collection_name      = data.aws_ssm_parameter.cdk["opensearch/collection-name"].insecure_value
  collection_arn       = data.aws_ssm_parameter.cdk["opensearch/collection-arn"].insecure_value
  namespaces_table     = data.aws_ssm_parameter.cdk["namespace/namespaces-table-name"].insecure_value
  sources_table        = "${local.name_prefix}-sources"
  sources_table_arn    = "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.sources_table}"
  namespaces_table_arn = "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.namespaces_table}"

  # parseEcrImageUri in infra/lib/utils/ecr-utils.ts: account and region from the host, the
  # repository up to the last ":" of the rest.
  image_host         = split("/", var.context_manager_image_uri)[0]
  image_ref          = trimprefix(var.context_manager_image_uri, "${local.image_host}/")
  image_repository   = strcontains(local.image_ref, ":") ? join(":", slice(split(":", local.image_ref), 0, length(split(":", local.image_ref)) - 1)) : local.image_ref
  ecr_repository_arn = "arn:aws:ecr:${split(".", local.image_host)[3]}:${split(".", local.image_host)[0]}:repository/${local.image_repository}"

  # Models. Without an explicit list, dev allows any model and other environments the query model.
  # effectiveRouterModelId in infra/lib/utils/model-region.ts: an unset router model keeps its own
  # `us.` default inside the US and follows the chat model elsewhere.
  in_us_geography = startswith(var.aws_region, "us-") && !startswith(var.aws_region, "us-gov-")
  router_model_id = coalesce(var.bedrock_router_model_id, local.in_us_geography ? null : var.bedrock_chat_model_id, "us.anthropic.claude-haiku-5-5")
  override_models = length(var.allowed_override_models) > 0 ? var.allowed_override_models : (var.env == "dev" ? null : [var.bedrock_llm_model_id])
  # OPEN_EMBEDDING_MODEL_IDS in infra/lib/aspects/deny-bedrock.ts.
  open_embedding_models = ["us.cohere.embed-v4:0", "amazon.titan-embed-text-v2:0"]
  # modelArns in deny-bedrock.ts: a model's own ARN and, for an inference profile (3+ dot parts,
  # isInferenceProfileId), also the model after its first dot, in every region.
  model_arns = { for id in distinct(concat([var.bedrock_llm_model_id, local.router_model_id, var.bedrock_embed_model_id], var.allowed_override_models, local.open_embedding_models)) : id => [
    for m in(length(split(".", id)) >= 3 ? [id, join(".", slice(split(".", id), 1, length(split(".", id))))] : [id]) :
    length(split(".", m)) >= 3 ? "arn:aws:bedrock:*:${local.account_id}:inference-profile/${m}" : "arn:aws:bedrock:*::foundation-model/${m}"
  ] }
  tier1_matcher_mode = var.serve_tier1_llm_matcher ? "cascade" : "spacy"

  # Federated Glue catalogs are named `{sanitized prefix}ds_*` by the federation provisioner.
  fed_catalog_prefix = "${replace(lower("${local.name_prefix}-"), "/[^a-z0-9]/", "")}ds_"
  athena_spill       = "${local.name_prefix}-athena-spill-${local.account_id}"
  athena_called      = { "ForAnyValue:StringEquals" = { "aws:CalledVia" = "athena.amazonaws.com" } }
  # CONNECTOR_TAG_KEY and CONNECTOR_SPILL_KMS_TAG_KEY in libs/ts-shared/src/constants.ts use the
  # fixed BRAND, not resource_prefix; namespaceTagKey uses resource_prefix.
  connector_tag = "aws:ResourceTag/coa:connector"

  # A remote CIDR equal to the VPC CIDR adds nothing: the CDK drops a rule that repeats one.
  remote_cidrs = [for c in distinct(concat(var.jdbc_peer_cidrs, var.jdbc_tgw_cidrs)) : c if c != local.vpc_cidr]
  jdbc_ports   = { 5432 = "PostgreSQL", 3306 = "MySQL", 1433 = "MSSQL", 5439 = "Redshift" }
  # COA-owned peers (Neptune, VKG) are reached by security group, in the egress blocks of
  # aws_security_group.agentcore; these rules are for what COA does not own. A graph source is a
  # customer Neptune cluster, so its in-VPC 8182 egress stays CIDR-based, as JDBC does.
  agentcore_egress = concat(
    [
      { cidr = "0.0.0.0/0", port = 443, description = "HTTPS to VPC endpoints and external services via NAT" },
    ],
    [{ cidr = local.vpc_cidr, port = 8182, description = "SPARQL (graph source) within VPC" }],
    [for port, db in local.jdbc_ports : { cidr = local.vpc_cidr, port = port, description = "${db} to JDBC sources within VPC" }],
    flatten([for cidr in local.remote_cidrs : concat(
      [for port, _ in local.jdbc_ports : { cidr = cidr, port = port, description = "JDBC port ${port} to peer network ${cidr}" }],
      [{ cidr = cidr, port = 8182, description = "SPARQL (graph source) to peer network ${cidr}" }],
    )]),
  )

  agentcore_assume_role = { for kind, name in { runtime = local.runtime_name, memory = local.memory_name } : kind => jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:bedrock-agentcore:${var.aws_region}:${local.account_id}:${kind}/${name}*" }
      }
      Effect    = "Allow"
      Principal = { Service = "bedrock-agentcore.amazonaws.com" }
    }]
  }) }
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network, storage and authnz stacks (published by those roots),
# and the SSM parameters the CDK reads at their CDK names (valueForStringParameter; the
# addDependency on namespace and auth in infra/bin/app.ts). The Athena results bucket name and the
# VKG endpoint come from the storage and vkg roots' CDK-named parameters, which carry the values
# infra/bin/app.ts passes as props.

data "aws_ssm_parameter" "network" {
  for_each = toset(["vpc-id", "vpc-cidr", "private-subnet-ids", "aoss-security-group-id", "neptune-security-group-id", "ecs-security-group-id", "lambda-security-group-id"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "storage" {
  for_each = toset(["neptune-cluster-endpoint", "neptune-cluster-resource-id", "ontology-artifacts-bucket-arn", "ontology-artifacts-bucket-name"])
  name     = "/${var.resource_prefix}/${var.env}/storage/${each.key}"
}

data "aws_ssm_parameter" "authnz" {
  for_each = toset(["roles-table-name", "roles-table-arn", "resource-role-mappings-table-name", "resource-role-mappings-table-arn"])
  name     = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset([
    "opensearch/endpoint", "opensearch/collection-name", "opensearch/collection-arn",
    "namespace/namespaces-table-name", "query/athena-results-bucket", "vkg/endpoint",
    "issuer", "userpool-client-id", "mcp-client-id", "authentication-group-token-name",
    "smus/dz-project-access-role-arn",
  ])
  name = "${local.ssm_prefix}/${each.key}"
}

# The runtime's security group. Its egress rules are inline, as in the CDK template: no other stack
# adds rules to it. The three ingress rules below go on network-root groups, which take only separate
# rules (see network/security-groups.tf).
#
# retainAgentCoreSecurityGroup (infra/lib/utils/agentcore-teardown.ts): the CDK retains the group,
# replacement included, because the runtime's ENIs hold it for hours after the runtime is gone;
# prevent_destroy keeps Terraform from trying. See ../README.md for the teardown.
resource "aws_security_group" "agentcore" {
  name_prefix = "${local.stack_name}-AgentCoreSG-"
  description = "AgentCore Runtime - Context Manager"
  vpc_id      = local.vpc_id

  dynamic "egress" {
    for_each = local.agentcore_egress
    content {
      description = egress.value.description
      cidr_blocks = [egress.value.cidr]
      protocol    = "tcp"
      from_port   = egress.value.port
      to_port     = egress.value.port
    }
  }
  egress {
    description     = "Neptune Gremlin/SPARQL"
    security_groups = [data.aws_ssm_parameter.network["neptune-security-group-id"].insecure_value]
    protocol        = "tcp"
    from_port       = 8182
    to_port         = 8182
  }
  egress {
    description     = "VKG SPARQL translation"
    security_groups = [data.aws_ssm_parameter.network["ecs-security-group-id"].insecure_value]
    protocol        = "tcp"
    from_port       = 8080
    to_port         = 8080
  }

  tags = { "${var.resource_prefix}:teardown" = "delete-after-eni-release" }

  lifecycle {
    prevent_destroy = true
  }
}

# Synthesized into the serve template (L1 CfnSecurityGroupIngress, against a cross-stack cycle),
# so this root owns them; the network root must not declare them.
resource "awscc_ec2_security_group_ingress" "aoss_vpce" {
  group_id                 = data.aws_ssm_parameter.network["aoss-security-group-id"].insecure_value
  source_security_group_id = aws_security_group.agentcore.id
  description              = "Allow HTTPS from AgentCore to AOSS VPC endpoint"
  ip_protocol              = "tcp"
  from_port                = 443
  to_port                  = 443
}

resource "awscc_ec2_security_group_ingress" "neptune" {
  group_id                 = data.aws_ssm_parameter.network["neptune-security-group-id"].insecure_value
  source_security_group_id = aws_security_group.agentcore.id
  description              = "Allow Neptune Gremlin/SPARQL from AgentCore runtime"
  ip_protocol              = "tcp"
  from_port                = 8182
  to_port                  = 8182
}

# The serve runtime is the only VKG client, so this replaces an ingress from the whole VPC CIDR.
resource "awscc_ec2_security_group_ingress" "vkg" {
  group_id                 = data.aws_ssm_parameter.network["ecs-security-group-id"].insecure_value
  source_security_group_id = aws_security_group.agentcore.id
  description              = "Allow VKG SPARQL translation from AgentCore runtime"
  ip_protocol              = "tcp"
  from_port                = 8080
  to_port                  = 8080
}

# Session metadata (DynamoDBTable): the index for session discovery; content stays in the memory.
# The CDK retains it in prod; prevent_destroy holds in every environment (see ../README.md).
resource "aws_dynamodb_table" "session_metadata" {
  name         = "${local.name_prefix}-session-metadata"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "userId"
  range_key    = "sessionId"

  attribute {
    name = "userId"
    type = "S"
  }
  attribute {
    name = "sessionId"
    type = "S"
  }
  attribute {
    name = "lastActiveAt"
    type = "S"
  }
  attribute {
    name = "nsLastActiveAt"
    type = "S"
  }

  global_secondary_index {
    name            = "userId-lastActiveAt-index"
    hash_key        = "userId"
    range_key       = "lastActiveAt"
    projection_type = "ALL"
  }
  global_secondary_index {
    name            = "userId-nsLastActiveAt-index"
    hash_key        = "userId"
    range_key       = "nsLastActiveAt"
    projection_type = "ALL"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
  point_in_time_recovery {
    enabled = true
  }
  server_side_encryption {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

# AgentCore Memory (the bedrockagentcore.Memory L2): conversation session state, with the service
# role the L2 creates. CloudFormation generates the role names; Terraform generates the suffix
# after a prefix naming the stack and construct.

resource "aws_iam_role" "memory" {
  name_prefix        = substr("${local.stack_name}-SessionMemoryServiceRole", 0, 38)
  assume_role_policy = local.agentcore_assume_role.memory
}

resource "aws_bedrockagentcore_memory" "session" {
  name                      = local.memory_name
  description               = "Conversation history for Playground multi-turn sessions"
  event_expiry_duration     = 30
  memory_execution_role_arn = aws_iam_role.memory.arn
}

# AgentCore Runtime (the bedrockagentcore.Runtime L2) and its execution role.

resource "aws_iam_role" "runtime" {
  name_prefix          = substr("${local.stack_name}-AgentCoreRuntimeExecutionRole", 0, 38)
  description          = "Execution role for Bedrock Agent Core Runtime"
  max_session_duration = 28800
  assume_role_policy   = local.agentcore_assume_role.runtime
}

locals {
  # The serve runtime holds NO identity GetSecretValue grant: it reads no platform
  # secret by identity (this deployment creates none of its own, and coa_serve calls
  # GetSecretValue only on a JDBC source's credential secret, reached through that
  # secret's own tag-conditioned resource policy). See serve-stack.ts for why a broad
  # `{prefix}-*` identity grant would leave an untagged credential secret readable.

  # The spill objects' KMS keys: only through S3, and only keys tagged as connector spill keys.
  spill_decrypt = {
    Sid       = "AthenaFederationSpillDecryptViaS3"
    Action    = "kms:Decrypt"
    Condition = { StringEquals = { "kms:ViaService" = "s3.${var.aws_region}.amazonaws.com", "aws:ResourceTag/coa:connector-spill" = "true" } }
    Effect    = "Allow"
    Resource  = "arn:aws:kms:${var.aws_region}:*:key/*"
  }

  # The CDK moves the statements past its inline-size limit into the overflow managed policy
  # (AgentCoreRuntimeExecutionRoleOverflowPolicy1), AthenaFederationSpillDecryptViaS3 first.
  runtime_overflow = concat([local.spill_decrypt], [
    # Read an in-account credential secret's TAGS (metadata only) so the runtime
    # can re-check the `<prefix>:namespace` binding on the direct-JDBC path before
    # GetSecretValue (coa_common.secret_binding). NOT GetSecretValue: with no
    # identity GetSecretValue grant (see above), a credential secret's value stays
    # reachable only through that secret's own tag-conditioned resource policy.
    # Mirrors the discovery/federation roles' DescribeSecretForNamespaceBinding.
    {
      Sid      = "DescribeSecretForNamespaceBinding"
      Action   = "secretsmanager:DescribeSecret"
      Effect   = "Allow"
      Resource = "arn:aws:secretsmanager:*:${local.account_id}:secret:*"
    },
    # aossProxyFn.grantInvoke(runtime.grantPrincipal).
    { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = [aws_lambda_function.aoss_proxy.arn, "${aws_lambda_function.aoss_proxy.arn}:*"] },
    # The graphrag retrievers' direct AOSS connection; the data-access policy below names the role too.
    { Action = "aoss:APIAccessAll", Effect = "Allow", Resource = local.collection_arn },
  ])

  logs_arn          = "arn:${local.partition}:logs:${var.aws_region}:${local.account_id}:log-group"
  workload_identity = "arn:${local.partition}:bedrock-agentcore:${var.aws_region}:${local.account_id}:workload-identity-directory/default"

  # The statements of the role's DefaultPolicy: the L2's own, then serve-stack.ts's in order.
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
      # Serve's only Bedrock access: the runtime role assumes the Bedrock role below.
      { Action = "sts:AssumeRole", Effect = "Allow", Resource = aws_iam_role.bedrock.arn },
      { Action = "ecr:GetAuthorizationToken", Effect = "Allow", Resource = "*" },
      # The pull grant on the pre-built image's repository.
      { Action = ["ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage", "ecr:BatchCheckLayerAvailability"], Effect = "Allow", Resource = local.ecr_repository_arn },
      { Action = "ssm:GetParameter", Effect = "Allow", Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/*" },
      # The shared ontology endpoint (T-Box).
      { Sid = "ServeNeptuneOntologyRead", Action = "neptune-db:ReadDataViaQuery", Effect = "Allow", Resource = local.neptune_cluster_arn },
      # A graph source's data endpoint (A-Box): the platform cluster and each configured one, SPARQL only.
      {
        Sid       = "ServeNeptuneSourceDataRead"
        Action    = "neptune-db:ReadDataViaQuery"
        Condition = { StringEquals = { "neptune-db:QueryLanguage" = "Sparql" } }
        Effect    = "Allow"
        Resource  = concat([local.neptune_cluster_arn], [for id in var.graph_source_neptune_clusters : "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${trimspace(id)}/*"])
      },
    ],
    [
      {
        # DataZone scan columns for the SQL firewall: assume the project-access role only.
        Action   = "sts:AssumeRole"
        Effect   = "Allow"
        Resource = data.aws_ssm_parameter.cdk["smus/dz-project-access-role-arn"].insecure_value
        Sid      = "ServeDataZoneProjectAccessAssume"
      },
      {
        Action   = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:BatchGetItem"]
        Effect   = "Allow"
        Resource = [local.sources_table_arn, "${local.sources_table_arn}/index/*", local.namespaces_table_arn, local.roles_table_arn, local.rrm_table_arn, "${local.rrm_table_arn}/index/*"]
      },
      {
        Action   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:DeleteItem", "dynamodb:UpdateItem"]
        Effect   = "Allow"
        Resource = [aws_dynamodb_table.session_metadata.arn, "${aws_dynamodb_table.session_metadata.arn}/index/*"]
      },
      {
        Action = ["s3:GetObject", "s3:ListBucket", "s3:PutObject", "s3:GetBucketLocation", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts", "s3:DeleteObject"]
        Effect = "Allow"
        Resource = [
          local.ontology_bucket_arn, "${local.ontology_bucket_arn}/*",
          "arn:aws:s3:::${local.athena_results}", "arn:aws:s3:::${local.athena_results}/*",
          "arn:aws:s3:::${local.name_prefix}-demo-data", "arn:aws:s3:::${local.name_prefix}-demo-data/*",
        ]
      },
      # Data-source buckets Athena reads outside Lake Formation, by name prefix.
      { Action = ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"], Effect = "Allow", Resource = ["arn:aws:s3:::${var.resource_prefix}-*", "arn:aws:s3:::${var.resource_prefix}-*/*"] },
      {
        Action   = ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:GetWorkGroup", "athena:GetDataCatalog"]
        Effect   = "Allow"
        Resource = ["arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/*", "arn:aws:athena:${var.aws_region}:${local.account_id}:datacatalog/*"]
      },
      # Stopping a query whose caller gave up waiting, in this deployment's workgroups only.
      { Sid = "ServeAthenaStopOwnQueries", Action = "athena:StopQueryExecution", Effect = "Allow", Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/${local.name_prefix}-*" },
      # The Redshift Data API has no resource-level scoping.
      { Action = ["redshift-data:ExecuteStatement", "redshift-data:DescribeStatement", "redshift-data:GetStatementResult", "redshift-data:ListStatements"], Effect = "Allow", Resource = "*" },
      # A statement has no ARN: the cancel is limited to the statements this role session ran.
      {
        Sid       = "ServeRedshiftCancelOwnStatements"
        Action    = "redshift-data:CancelStatement"
        Condition = { StringEquals = { "redshift-data:statement-owner-iam-userid" = "$${aws:userid}" } }
        Effect    = "Allow"
        Resource  = "*"
      },
      { Action = "redshift-serverless:GetCredentials", Effect = "Allow", Resource = "arn:aws:redshift-serverless:${var.aws_region}:${local.account_id}:workgroup/*" },
      {
        Action = ["glue:GetCatalog", "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions", "glue:GetConnection", "glue:GetUnfilteredTableMetadata", "glue:GetUnfilteredPartitionMetadata"]
        Effect = "Allow"
        Resource = [for r in [
          "catalog", "catalog/*", "database/*", "table/*/*",
          "connection/${local.fed_catalog_prefix}*", "catalog/${local.fed_catalog_prefix}*", "database/${local.fed_catalog_prefix}*/*", "table/${local.fed_catalog_prefix}*/*/*",
        ] : "arn:aws:glue:${var.aws_region}:${local.account_id}:${r}"]
      },
      { Action = "lakeformation:GetDataAccess", Effect = "Allow", Resource = "*" },
      {
        Action   = ["s3:GetObject", "s3:PutObject", "s3:ListBucket", "s3:GetBucketLocation", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts", "s3:DeleteObject"]
        Effect   = "Allow"
        Resource = ["arn:aws:s3:::${local.athena_spill}", "arn:aws:s3:::${local.athena_spill}/*"]
      },
      # Custom Athena connectors: only while Athena acts for this role, only on tagged functions;
      # the Deny closes the same-account escalation through an Athena UDF.
      {
        Sid       = "AthenaFederationConnectorInvoke"
        Action    = "lambda:InvokeFunction"
        Condition = merge(local.athena_called, { StringEquals = { (local.connector_tag) = "true" } })
        Effect    = "Allow"
        Resource  = "arn:aws:lambda:${var.aws_region}:*:function:*"
      },
      {
        Sid       = "DenyAthenaInvokeOfUntaggedFunctions"
        Action    = "lambda:InvokeFunction"
        Condition = merge(local.athena_called, { StringNotEquals = { (local.connector_tag) = "true" } })
        Effect    = "Deny"
        Resource  = "arn:aws:lambda:*:${local.account_id}:function:*"
      },
      # Spill reads in the customer's bucket, bounded by CONNECTOR_SPILL_KEY_GLOB.
      {
        Sid       = "AthenaFederationSpillRead"
        Action    = "s3:GetObject"
        Condition = merge(local.athena_called, { StringEquals = { "aws:RequestedRegion" = var.aws_region } })
        Effect    = "Allow"
        Resource  = "arn:aws:s3:::*/connectors/*/spills/*"
      },
      {
        Sid       = "AthenaFederationSpillBucketLocation"
        Action    = "s3:GetBucketLocation"
        Condition = merge(local.athena_called, { StringEquals = { "aws:RequestedRegion" = var.aws_region } })
        Effect    = "Allow"
        Resource  = "arn:aws:s3:::*"
      },
      {
        Sid       = "AthenaFederationSpillList"
        Action    = "s3:ListBucket"
        Condition = merge(local.athena_called, { StringEquals = { "aws:RequestedRegion" = var.aws_region }, StringLike = { "s3:prefix" = "connectors/*/spills/*" } })
        Effect    = "Allow"
        Resource  = "arn:aws:s3:::*"
      },
    ],
    # InvokeMetricApiDirect (serve-stack.ts): governed Tier 1 and structured requests invoke the metric API function and
    # only it. The role is the trust boundary for who may send such an event: no wildcard, no qualifier.
    [{ Sid = "InvokeMetricApiDirect", Action = "lambda:InvokeFunction", Effect = "Allow", Resource = local.metric_service_lambda_arn }],
  )
}

resource "aws_iam_role_policy" "runtime" {
  name   = "AgentCoreRuntimeExecutionRoleDefaultPolicyE7874FBB"
  role   = aws_iam_role.runtime.id
  policy = jsonencode({ Version = "2012-10-17", Statement = local.runtime_statements })
}

resource "aws_iam_policy" "runtime_overflow" {
  name_prefix = "${local.stack_name}-AgentCoreRuntimeExecutionRoleOverflowPolicy1"
  description = "Part of the policies for ${local.stack_name}/AgentCoreRuntime/ExecutionRole"
  path        = "/"
  policy      = jsonencode({ Version = "2012-10-17", Statement = local.runtime_overflow })
}

resource "aws_iam_role_policy_attachment" "runtime_overflow" {
  role       = aws_iam_role.runtime.name
  policy_arn = aws_iam_policy.runtime_overflow.arn
}

resource "aws_bedrockagentcore_agent_runtime" "context_manager" {
  agent_runtime_name = local.runtime_name
  description        = "Context Manager orchestration service"
  role_arn           = aws_iam_role.runtime.arn

  # AgentRuntimeArtifact.fromImageUri.
  agent_runtime_artifact {
    container_configuration {
      container_uri = var.context_manager_image_uri
    }
  }

  # RuntimeAuthorizerConfiguration.usingJWT: no allowed clients (client_id is an access-token-only
  # claim and would reject the ID tokens the callers send); the audience is the web and MCP clients.
  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url    = "${data.aws_ssm_parameter.cdk["issuer"].insecure_value}/.well-known/openid-configuration"
      allowed_audience = [data.aws_ssm_parameter.cdk["userpool-client-id"].insecure_value, data.aws_ssm_parameter.cdk["mcp-client-id"].insecure_value]
    }
  }

  # RuntimeNetworkConfiguration.usingVpc on agentCoreSupportedSubnets: the network root pins the
  # VPC to the AgentCore-supported AZs, so every private subnet passes that filter.
  network_configuration {
    network_mode = "VPC"
    network_mode_config {
      security_groups = [aws_security_group.agentcore.id]
      subnets         = local.private_subnet_ids
    }
  }

  protocol_configuration {
    server_protocol = "HTTP"
  }

  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  environment_variables = local.runtime_environment

  # The Runtime construct's check, on the variables it is given (COA_BEDROCK_ROLE_ARN is the
  # stack's property override): every optional setting counts toward the limit.
  lifecycle {
    precondition {
      condition     = length(local.runtime_environment) - 1 <= 50
      error_message = "Too many environment variables: ${length(local.runtime_environment) - 1}. Maximum allowed is 50"
    }
  }

  # CloudFormation creates the role and its policies first (DependsOn).
  depends_on = [aws_iam_role_policy.runtime, aws_iam_role_policy_attachment.runtime_overflow]
}

locals {
  # The runtime's environmentVariables, plus COA_BEDROCK_ROLE_ARN (the stack's property override).
  # The optional ones are absent unless set, as in the CDK.
  runtime_environment = merge(
    local.brand_env,
    # Serve defaults to INFO. Reuse the slot for an extended metric timeout.
    var.query_integration_timeout_s > 29 ? { QUERY_INTEGRATION_TIMEOUT_S = tostring(var.query_integration_timeout_s) } : { LOG_LEVEL = "INFO" },
    {
      ENVIRONMENT                        = var.env
      SSM_PREFIX                         = local.ssm_prefix
      AWS_REGION                         = var.aws_region
      NEPTUNE_ENDPOINT                   = local.neptune_endpoint
      VKG_ENDPOINT                       = data.aws_ssm_parameter.cdk["vkg/endpoint"].insecure_value
      OPENSEARCH_ENDPOINT                = local.opensearch_endpoint
      OPENSEARCH_PROXY_LAMBDA_ARN        = aws_lambda_function.aoss_proxy.arn
      ATHENA_OUTPUT_S3                   = "s3://${local.athena_results}/"
      SOURCES_DATA_BUCKET                = "${local.name_prefix}-sources-data-${local.account_id}"
      ATHENA_WORKGROUP_PREFIX            = "${local.name_prefix}-"
      REDSHIFT_SERVE_DATABASE            = var.redshift_serve_database
      OSS_ONTOLOGY_INDEX                 = local.collection_name
      TIER3_STRATEGY                     = var.tier3_strategy
      LEXICAL_RETRIEVER_STRATEGY         = var.lexical_retriever_strategy
      DEEP_REASONING_TIME_BUDGET_S       = var.deep_reasoning_time_budget_s
      DEEP_REASONING_PER_TOOL_TIMEOUT_S  = var.deep_reasoning_per_tool_timeout_s
      DEEP_REASONING_SYNTHESIS_RESERVE_S = var.deep_reasoning_synthesis_reserve_s
      DEEP_REASONING_ONTOLOGY_TIMEOUT_S  = tostring(var.deep_reasoning_ontology_timeout_s)
      NEPTUNE_TIMEOUT                    = tostring(var.neptune_timeout_s)
      RESOLVE_TIMEOUT_S                  = var.resolve_timeout_s
      TIER1_METRIC_TIMEOUT_S             = var.tier1_metric_timeout_s
      ALLOW_NO_GUARDRAIL                 = var.env != "prod" ? "true" : "false"
      TIER1_MATCHER_MODE                 = local.tier1_matcher_mode
      # DEFAULT_GRAPH_URI_BASE in infra/lib/constants.ts, the writers' base too.
      GRAPH_URI_TEMPLATE           = "https://ontology-workbench.local/{namespace}"
      DATA_SOURCES_TABLE           = local.sources_table
      NAMESPACES_TABLE             = local.namespaces_table
      ROLES_TABLE_NAME             = local.roles_table_name
      RRM_TABLE_NAME               = local.rrm_table_name
      GROUP_CLAIM_NAME             = data.aws_ssm_parameter.cdk["authentication-group-token-name"].insecure_value
      MEMORY_ID                    = aws_bedrockagentcore_memory.session.id
      SESSION_METADATA_TABLE       = aws_dynamodb_table.session_metadata.name
      SCL_CEDAR_FAIL_OPEN_NO_ROLES = tostring(var.cedar_fail_open_no_roles)
      BEDROCK_MODEL_ID             = var.bedrock_llm_model_id
      ROUTER_MODEL_ID              = local.router_model_id
      DOC_SIGNAL_MIN_SCORE         = tostring(var.doc_signal_min_score)
      DOC_SIGNAL_STANDOUT_MARGIN   = tostring(var.doc_signal_standout_margin)
      BEDROCK_EMBED_MODEL_ID       = var.bedrock_embed_model_id
      # For runtime SHACL validation; not ONTOLOGY_BUCKET, which also turns on the Tier-2 few-shot
      # example loader.
      SHACL_ARTIFACTS_BUCKET = local.ontology_bucket_name
      COA_BEDROCK_ROLE_ARN   = aws_iam_role.bedrock.arn
    },
    # The deep-reasoning stop signals are set only when given (stopSignalEnv in serve-stack.ts): serve's code defaults
    # (0, 0, 2, false) are what an unset one means, and the runtime allows 50 variables.
    { for k, v in {
      SERVE_GUARDRAILS_DISABLED                    = var.serve_guardrails_disabled
      ROUTER_ENABLED                               = var.router_enabled
      SERVE_NL2SQL_GRAPH_EXPAND                    = var.serve_nl2sql_graph_expand
      DEEP_REASONING_DEFAULT_OPTIONS               = var.serve_deep_reasoning_default_options
      SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES         = var.serve_nl2sql_graph_expand_max_tables
      SERVE_VKG_TRANSLATION_TIMEOUT_S              = var.serve_vkg_translation_timeout_s
      SERVE_GRAPH_TIER1                            = var.serve_graph_tier1
      DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE    = var.deep_reasoning_sufficiency_min_confidence
      DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD = var.deep_reasoning_progress_similarity_threshold
      DEEP_REASONING_STABILITY_STEPS               = var.deep_reasoning_stability_steps
      DEEP_REASONING_STOP_TELEMETRY                = var.deep_reasoning_stop_telemetry
      METRIC_SERVICE_LAMBDA_ARN                    = local.metric_service_lambda_arn
      SERVE_TIER1_ROUTE_SECONDS                    = var.serve_tier1_route_seconds == null ? null : tostring(var.serve_tier1_route_seconds)
      SERVE_TIER1_REFRESH_INTERVAL_S               = var.serve_tier1_refresh_interval_s
      TIER1_MATCHER_MODEL_ID                       = local.tier1_matcher_mode == "cascade" ? var.bedrock_llm_model_id : null
      ALLOWED_OVERRIDE_MODELS                      = local.override_models != null ? join(",", local.override_models) : null
    } : k => v if v != null },
    # shaclSwitchEnv in serve-stack.ts: each switch only when set, as "true" or "false".
    { for name, value in {
      SHACL_VALIDATION_ENABLED       = var.shacl_validation_enabled
      SHACL_BLOCKING                 = var.shacl_blocking
      SHACL_GRAPH_VALIDATION_ENABLED = var.shacl_graph_validation_enabled
      SHACL_DR_VALIDATION_ENABLED    = var.shacl_dr_validation_enabled
    } : name => tostring(contains(["true", "1", "yes"], lower(trimspace(value)))) if value != null },
  )
}

# Serve's only Bedrock role: query model, embeddings, SessionMemory and the guardrails, assumed by
# the runtime role only.

resource "aws_iam_role" "bedrock" {
  name                 = "${local.name_prefix}-serve-bedrock"
  description          = "Serve's query model, embeddings and SessionMemory; assumed by the serve runtime role only"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:PrincipalAccount" = local.account_id } }
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.runtime.arn }
    }]
  })
}

resource "aws_iam_role_policy" "bedrock" {
  name = "BedrockRoleDefaultPolicyD80A9626"
  role = aws_iam_role.bedrock.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
        Effect = "Allow"
        # A per-request override is invoked on this role too, and so is the router's model.
        Resource = local.override_models != null ? flatten([for id in distinct(concat([var.bedrock_llm_model_id, local.router_model_id], local.override_models)) : local.model_arns[id]]) : [
          "arn:aws:bedrock:*:${local.account_id}:inference-profile/*",
          "arn:aws:bedrock:*::foundation-model/*",
        ]
      },
      # The open embedding models and the configured one.
      {
        Action   = "bedrock:InvokeModel"
        Effect   = "Allow"
        Resource = distinct(flatten([for id in concat(local.open_embedding_models, [var.bedrock_embed_model_id]) : local.model_arns[id]]))
      },
      {
        Action   = ["bedrock-agentcore:CreateEvent", "bedrock-agentcore:DeleteEvent", "bedrock-agentcore:ListEvents", "bedrock-agentcore:GetEvent", "bedrock-agentcore:ListSessions", "bedrock-agentcore:ListActors"]
        Effect   = "Allow"
        Resource = aws_bedrockagentcore_memory.session.arn
      },
      # The retrieval screener's ApplyGuardrail; with a guardrail profile, the profile in every Region.
      {
        Action   = "bedrock:ApplyGuardrail"
        Effect   = "Allow"
        Resource = concat(["arn:aws:bedrock:${var.aws_region}:${local.account_id}:guardrail/*"], trimspace(var.guardrail_profile) != "" ? ["arn:aws:bedrock:*:${local.account_id}:guardrail-profile/${trimspace(var.guardrail_profile)}"] : [])
      },
    ]
  })
}

# The serve runtime's AOSS data access (the graphrag lexical-baseline retriever).

locals {
  # aossName() in infra/lib/context.ts: past 32 characters, the first 25 without trailing dashes
  # plus "-" and the first 6 hex digits of the full name's SHA-256.
  aoss_policy_names = { for n in ["proxy-read-only", "serve-read-only"] : n => (
    length("${local.name_prefix}-${n}") <= 32 ? "${local.name_prefix}-${n}" : "${replace(substr("${local.name_prefix}-${n}", 0, 25), "/-+$/", "")}-${substr(sha256("${local.name_prefix}-${n}"), 0, 6)}"
  ) }

  aoss_read_rules = [
    { ResourceType = "index", Resource = ["index/${local.collection_name}/*"], Permission = ["aoss:DescribeIndex", "aoss:ReadDocument"] },
    { ResourceType = "collection", Resource = ["collection/${local.collection_name}"], Permission = ["aoss:DescribeCollectionItems"] },
  ]
}

# AOSS rejects an update that only removes the description: keep it in step with the CDK.
resource "aws_opensearchserverless_access_policy" "serve" {
  name        = local.aoss_policy_names["serve-read-only"]
  type        = "data"
  description = "Read-only data access for AgentCore runtime task"
  policy      = jsonencode([{ Rules = local.aoss_read_rules, Principal = [aws_iam_role.runtime.arn] }])
}

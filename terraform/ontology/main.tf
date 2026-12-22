# Ontology stack: the hand-maintained Terraform twin of infra/lib/stacks/services/ontology-stack.ts,
# the ontology engine: its table, the ECS cluster, task definition and Cloud Map service (this
# file), the API proxy function (function.tf), the alarms, OOM rule and dashboards
# (monitoring.tf) and the SSM parameters (parameters.tf). Pre-built image mode only. Apply it after
# network, storage, authnz, namespace, sources, guardrail (unless deny_bedrock) and eni-warm.
#
# The API proxy's code is built by the CDK: run `node terraform/scripts/build-lambda-assets.mjs
# ontology` before `plan` (see ../README.md).
#
# The ECS group's ingress rule from the Lambda group on the container port, which the stack adds,
# lives in the network root (security-groups.tf), as CloudFormation puts it in the network stack.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-ontology"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix
  guardrails   = !var.deny_bedrock

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "ontology-engine"
  }

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function and container.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  # allowedOrigin in infra/bin/app.ts: the UI custom domain, else "*" outside prod.
  allowed_origin = var.ui_domain != "" ? "https://${var.ui_domain}" : "*"

  # Model ids: the config's, else the shared defaults; grounding follows the chat model.
  grounding_model_id = coalesce(var.bedrock_grounding_llm_model_id, var.bedrock_chat_model_id)
  grounding_distinct = local.grounding_model_id != var.bedrock_chat_model_id
  # effectiveRuleModelId in infra/lib/utils/model-region.ts: an unset rule model keeps its own
  # `us.` default inside the US and follows the chat model elsewhere.
  in_us_geography = startswith(var.aws_region, "us-") && !startswith(var.aws_region, "us-gov-")
  rule_model_id   = coalesce(var.bedrock_rule_model_id, local.in_us_geography ? null : var.bedrock_chat_model_id, "us.anthropic.claude-opus-5-5")

  # guardrailProfileResources in infra/lib/context.ts.
  guardrail_profile_arns = trimspace(var.guardrail_profile) == "" ? [] : ["arn:aws:bedrock:*:${local.account_id}:guardrail-profile/${trimspace(var.guardrail_profile)}"]
  guardrail_param        = "${local.ssm_prefix}/bedrock/guardrail-id"
  # The retrieval guardrail the Ontology designer assistant screens with, read at deploy time.
  retrieval_guardrail_id      = local.guardrails ? data.aws_ssm_parameter.guardrail["retrieval-guardrail-id"].insecure_value : null
  retrieval_guardrail_version = local.guardrails ? data.aws_ssm_parameter.guardrail["retrieval-guardrail-version"].insecure_value : null

  # ContainerImage.fromEcrRepository(repo, imageUri.split(":").pop() || "latest"): account and
  # region from the repository ARN, the tag from the URI.
  ecr_arn_parts = split(":", var.ecr_repository_arn)
  image_tag     = reverse(split(":", var.ontology_engine_image_uri))[0] != "" ? reverse(split(":", var.ontology_engine_image_uri))[0] : "latest"
  image         = "${local.ecr_arn_parts[4]}.dkr.ecr.${local.ecr_arn_parts[3]}.${data.aws_partition.current.dns_suffix}/${var.ecr_repository_name}:${local.image_tag}"

  private_subnet_ids     = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  ecs_security_group     = data.aws_ssm_parameter.network["ecs-security-group-id"].insecure_value
  lambda_security_group  = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value
  service_namespace_id   = data.aws_ssm_parameter.network["service-namespace-id"].insecure_value
  service_namespace_arn  = data.aws_ssm_parameter.network["service-namespace-arn"].insecure_value
  service_namespace_name = data.aws_ssm_parameter.network["service-namespace-name"].insecure_value

  neptune_endpoint    = data.aws_ssm_parameter.storage["neptune-cluster-endpoint"].insecure_value
  ontology_bucket     = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-name"].insecure_value
  ontology_bucket_arn = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-arn"].insecure_value
  rrm_table_name      = data.aws_ssm_parameter.authnz["resource-role-mappings-table-name"].insecure_value
  rrm_table_arn       = data.aws_ssm_parameter.authnz["resource-role-mappings-table-arn"].insecure_value
  domain_id           = data.aws_ssm_parameter.namespace["domain-id"].insecure_value

  opensearch_endpoint        = data.aws_ssm_parameter.cdk["opensearch/endpoint"].insecure_value
  opensearch_collection_name = data.aws_ssm_parameter.cdk["opensearch/collection-name"].insecure_value
  opensearch_collection_arn  = data.aws_ssm_parameter.cdk["opensearch/collection-arn"].insecure_value
  namespaces_table_name      = data.aws_ssm_parameter.cdk["namespace/namespaces-table-name"].insecure_value
  sources_table_name         = data.aws_ssm_parameter.cdk["sources/sources-table-name"].insecure_value
  project_access_role_arn    = data.aws_ssm_parameter.cdk["smus/dz-project-access-role-arn"].insecure_value
  idempotency_table          = data.aws_ssm_parameter.cdk["authnz/idempotency-table-name"].insecure_value

  # storage-stack.ts formats the Neptune data-access ARN as <cluster resource id>/*.
  neptune_cluster_arn = "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${data.aws_ssm_parameter.storage["neptune-cluster-resource-id"].insecure_value}/*"

  # Both tables are imported by name (Table.fromTableName), so their grants name the ARN.
  table_arn_base       = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table"
  namespaces_table_arn = "${local.table_arn_base}/${local.namespaces_table_name}"
  sources_table_arn    = "${local.table_arn_base}/${local.sources_table_name}"

  sources_api_fn_name = "${local.name_prefix}-sources-api"
  endpoint            = "http://ontology-engine.${local.service_namespace_name}:${var.ontology_container_port}"

  # aossName in infra/lib/context.ts: the prefixed name, shortened with a hash past 32 characters.
  aoss_policy_name = length("${local.name_prefix}-ontology-oss") <= 32 ? "${local.name_prefix}-ontology-oss" : "${replace(substr("${local.name_prefix}-ontology-oss", 0, 25), "/-+$/", "")}-${substr(sha256("${local.name_prefix}-ontology-oss"), 0, 6)}"

  ecs_tasks_assume_role = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" } }]
  })

  # Table.grantReadData and the stream-read statement CDK adds next to it.
  table_read_actions   = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"]
  table_stream_actions = ["dynamodb:GetRecords", "dynamodb:GetShardIterator"]
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network, storage, authnz and namespace stacks (published by those
# roots), and the SSM parameters the CDK reads at their CDK names (valueForStringParameter; the
# addDependency on namespace, sources, authnz and guardrail in infra/bin/app.ts).

data "aws_ssm_parameter" "network" {
  for_each = toset([
    "private-subnet-ids",
    "ecs-security-group-id",
    "lambda-security-group-id",
    "service-namespace-id",
    "service-namespace-arn",
    "service-namespace-name",
  ])
  name = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "storage" {
  for_each = toset([
    "neptune-cluster-endpoint",
    "neptune-cluster-resource-id",
    "ontology-artifacts-bucket-name",
    "ontology-artifacts-bucket-arn",
  ])
  name = "/${var.resource_prefix}/${var.env}/storage/${each.key}"
}

data "aws_ssm_parameter" "authnz" {
  for_each = toset(["resource-role-mappings-table-name", "resource-role-mappings-table-arn"])
  name     = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
}

# smusDomainId, which the CDK imports from the namespace stack's export.
data "aws_ssm_parameter" "namespace" {
  for_each = toset(["domain-id"])
  name     = "/${var.resource_prefix}/${var.env}/namespace/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset([
    "opensearch/endpoint",
    "opensearch/collection-name",
    "opensearch/collection-arn",
    "namespace/namespaces-table-name",
    "sources/sources-table-name",
    "smus/dz-project-access-role-arn",
    "authnz/idempotency-table-name",
  ])
  name = "${local.ssm_prefix}/${each.key}"
}

# bedrockGuardrails false (deny_bedrock) reads no guardrail parameter: the guardrail stack is absent.
data "aws_ssm_parameter" "guardrail" {
  for_each = local.guardrails ? toset(["retrieval-guardrail-id", "retrieval-guardrail-version"]) : toset([])
  name     = "${local.ssm_prefix}/bedrock/${each.key}"
}

# Single-table PK/SK design. The CDK retains it when env is "prod" and deletes it otherwise;
# prevent_destroy cannot depend on env, so it is set in every environment (see terraform/README.md
# for a non-prod teardown).
resource "aws_dynamodb_table" "ontology_engine" {
  name         = "${local.name_prefix}-ontology-engine"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  dynamic "attribute" {
    for_each = ["PK", "SK"]
    content {
      name = attribute.value
      type = "S"
    }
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

resource "aws_ecs_cluster" "ontology" {
  name = "${local.name_prefix}-ontology-cluster"
}

# The default task and execution roles of ecs.FargateTaskDefinition. CloudFormation generates
# their names; Terraform generates the suffix after a prefix naming the stack and construct.
resource "aws_iam_role" "task" {
  name_prefix        = substr("${local.stack_name}-OntologyTaskDefTaskRole", 0, 38)
  assume_role_policy = local.ecs_tasks_assume_role
}

# The task role's grants in ontology-stack.ts, in order.
resource "aws_iam_role_policy" "task" {
  name = "OntologyTaskDefTaskRoleDefaultPolicy1169101A"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        # Neptune: SPARQL queries and the Graph Store Protocol.
        {
          Action   = ["neptune-db:ReadDataViaQuery", "neptune-db:WriteDataViaQuery", "neptune-db:DeleteDataViaQuery", "neptune-db:GetQueryStatus", "neptune-db:CancelQuery"]
          Effect   = "Allow"
          Resource = local.neptune_cluster_arn
        },
        # The engine only reads openCypher (the Ontology designer's query console), so Neptune
        # refuses an openCypher write or delete from this role; SPARQL writes are unaffected.
        {
          Sid       = "NoOpenCypherWrites"
          Action    = ["neptune-db:WriteDataViaQuery", "neptune-db:DeleteDataViaQuery"]
          Condition = { StringEquals = { "neptune-db:QueryLanguage" = "OpenCypher" } }
          Effect    = "Deny"
          Resource  = local.neptune_cluster_arn
        },
        { Action = "aoss:APIAccessAll", Effect = "Allow", Resource = local.opensearch_collection_arn },
        # table.grantReadWriteData.
        {
          Action   = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:BatchWriteItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"]
          Effect   = "Allow"
          Resource = [aws_dynamodb_table.ontology_engine.arn]
        },
        { Action = local.table_stream_actions, Effect = "Allow", Resource = [aws_dynamodb_table.ontology_engine.arn] },
        # ontologyArtifactsBucket.grantReadWrite.
        {
          Action   = ["s3:GetObject*", "s3:GetBucket*", "s3:List*", "s3:DeleteObject*", "s3:PutObject", "s3:PutObjectLegalHold", "s3:PutObjectRetention", "s3:PutObjectTagging", "s3:PutObjectVersionTagging", "s3:Abort*"]
          Effect   = "Allow"
          Resource = [local.ontology_bucket_arn, "${local.ontology_bucket_arn}/*"]
        },
        # grantReadData on the namespaces and sources tables.
        { Action = local.table_read_actions, Effect = "Allow", Resource = [local.namespaces_table_arn] },
        { Action = local.table_stream_actions, Effect = "Allow", Resource = [local.namespaces_table_arn] },
        { Action = local.table_read_actions, Effect = "Allow", Resource = [local.sources_table_arn] },
        { Action = local.table_stream_actions, Effect = "Allow", Resource = [local.sources_table_arn] },
        # Bedrock: Converse and embeddings, plus ApplyGuardrail unless deny_bedrock.
        {
          Action = concat(["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:Converse"], local.guardrails ? ["bedrock:ApplyGuardrail"] : [])
          Effect = "Allow"
          Resource = concat(
            ["arn:aws:bedrock:*::foundation-model/*", "arn:aws:bedrock:*:${local.account_id}:inference-profile/*"],
            local.guardrails ? concat(["arn:aws:bedrock:${var.aws_region}:${local.account_id}:guardrail/*"], local.guardrail_profile_arns) : [],
          )
        },
        # The first-time Marketplace subscription handshake of a Bedrock model; no resource type.
        { Action = ["aws-marketplace:ViewSubscriptions", "aws-marketplace:Subscribe"], Effect = "Allow", Resource = "*" },
      ],
      local.guardrails ? [
        { Action = "ssm:GetParameter", Effect = "Allow", Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.guardrail_param}" },
      ] : [],
      [
        # DataZone reads also need project membership, through the project access role.
        {
          Action   = ["datazone:GetAsset", "datazone:SearchAssets", "datazone:Search", "datazone:GetProject"]
          Effect   = "Allow"
          Resource = ["arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/${local.domain_id}", "arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/${local.domain_id}/*"]
        },
        { Action = "sts:AssumeRole", Effect = "Allow", Resource = local.project_access_role_arn },
        { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = "arn:aws:lambda:${var.aws_region}:${local.account_id}:function:${local.sources_api_fn_name}" },
        { Action = "events:PutEvents", Effect = "Allow", Resource = "arn:aws:events:${var.aws_region}:${local.account_id}:event-bus/default" },
        # PutMetricData has no resource-level scoping; restricted by metric namespace.
        {
          Action    = "cloudwatch:PutMetricData"
          Condition = { StringEquals = { "cloudwatch:namespace" = ["COA/Ontology", "COA/Guardrails"] } }
          Effect    = "Allow"
          Resource  = "*"
        },
      ],
    )
  })
}

resource "aws_iam_role" "execution" {
  name_prefix        = substr("${local.stack_name}-OntologyTaskDefExecutionRole", 0, 38)
  assume_role_policy = local.ecs_tasks_assume_role
}

resource "aws_iam_role_policy" "execution" {
  name = "OntologyTaskDefExecutionRoleDefaultPolicyB3C5B8F6"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # grantGuardDutyAgentPull in infra/lib/utils/guardduty-agent.ts: the agent repo's account
      # differs per region.
      {
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:ecr:${var.aws_region}:*:repository/aws-guardduty-agent-fargate"
      },
      # The pull grant fromEcrRepository adds for the pre-built image.
      {
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"]
        Effect   = "Allow"
        Resource = var.ecr_repository_arn
      },
      { Action = "ecr:GetAuthorizationToken", Effect = "Allow", Resource = "*" },
      # The container's awslogs driver; CloudFormation's log group Arn ends in ":*".
      {
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Effect   = "Allow"
        Resource = "${aws_cloudwatch_log_group.container.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "container" {
  name              = "/ecs/${local.name_prefix}-ontology-engine"
  retention_in_days = 30
}

resource "aws_ecs_task_definition" "ontology" {
  family                   = "${local.name_prefix}-ontology-engine"
  cpu                      = tostring(var.ontology_cpu)
  memory                   = tostring(var.ontology_memory_mib)
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  task_role_arn            = aws_iam_role.task.arn
  execution_role_arn       = aws_iam_role.execution.arn

  container_definitions = jsonencode([{
    name      = "${local.name_prefix}-ontology-engine"
    image     = local.image
    essential = true
    environment = [for k, v in merge(
      {
        WORKBENCH_BACKEND         = "opensearch_neptune"
        NDB_ENDPOINT              = "https://${local.neptune_endpoint}:8182"
        NDB_IAM_AUTH              = "true"
        NDB_REGION                = var.aws_region
        OSS_ENDPOINT              = local.opensearch_endpoint
        OSS_REGION                = var.aws_region
        OSS_INDEX                 = local.opensearch_collection_name
        OSS_DIMENSIONS            = tostring(var.bedrock_embed_dimensions)
        ONTOLOGY_ARTIFACTS_BUCKET = local.ontology_bucket
        DYNAMODB_TABLE            = aws_dynamodb_table.ontology_engine.name
        DYNAMODB_REGION           = var.aws_region
        BEDROCK_REGION            = var.aws_region
        BEDROCK_EMBED_MODEL_ID    = var.bedrock_embed_model_id
        BEDROCK_EMBED_DIMENSIONS  = tostring(var.bedrock_embed_dimensions)
        LLM_MODEL_ID              = var.bedrock_induction_llm_model_id
        DESCRIPTION_LLM_MODEL_ID  = var.bedrock_induction_llm_model_id
        BEDROCK_CHAT_MODEL_ID     = var.bedrock_chat_model_id
        GROUNDING_LLM_MODEL_ID    = local.grounding_model_id
        BEDROCK_RULE_MODEL_ID     = local.rule_model_id
        LLM_REGION                = var.aws_region
        CATALOG_SOURCE            = "smus"
        SMUS_DOMAIN_ID            = local.domain_id
        NAMESPACES_TABLE          = local.namespaces_table_name
        DATASOURCES_TABLE         = local.sources_table_name
        SOURCES_TABLE             = local.sources_table_name
        PROJECT_ACCESS_ROLE_ARN   = local.project_access_role_arn
        SOURCES_API_FN_NAME       = local.sources_api_fn_name
        INDUCE_OUTPUT_DIR         = "/tmp/induce"
        PORT                      = tostring(var.ontology_container_port)
      },
      local.guardrails ? {
        GUARDRAIL_SSM_PARAM         = local.guardrail_param
        RETRIEVAL_GUARDRAIL_ID      = local.retrieval_guardrail_id
        RETRIEVAL_GUARDRAIL_VERSION = local.retrieval_guardrail_version
      } : {},
      trimspace(var.oops_endpoint) != "" ? { OOPS_ENDPOINT = trimspace(var.oops_endpoint) } : {},
      local.brand_env,
    ) : { name = k, value = v }]
    portMappings = [{ containerPort = var.ontology_container_port, protocol = "tcp" }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.container.name
        "awslogs-stream-prefix" = "ontology-engine"
        "awslogs-region"        = var.aws_region
      }
    }
    healthCheck = {
      command     = ["CMD-SHELL", "curl -sf http://localhost:${var.ontology_container_port}/health || exit 1"]
      interval    = 30
      timeout     = 10
      retries     = 5
      startPeriod = 90
    }
  }])
}

# Full CRUD on the collection's indexes for the embeddings.
resource "aws_opensearchserverless_access_policy" "ontology" {
  name = local.aoss_policy_name
  type = "data"
  policy = jsonencode([{
    Rules = [
      {
        ResourceType = "index"
        Resource     = ["index/${local.opensearch_collection_name}/*"]
        Permission   = ["aoss:CreateIndex", "aoss:DescribeIndex", "aoss:UpdateIndex", "aoss:DeleteIndex", "aoss:ReadDocument", "aoss:WriteDocument"]
      },
      { ResourceType = "collection", Resource = ["collection/${local.opensearch_collection_name}"], Permission = ["aoss:DescribeCollectionItems"] },
    ]
    Principal = [aws_iam_role.task.arn]
  }])
}

# cloudMapOptions: A records under ontology-engine.<namespace>, resolvable VPC-wide (the API
# proxy reaches the service this way; Service Connect names resolve only inside ECS tasks).
resource "aws_service_discovery_service" "ontology" {
  name = "ontology-engine"

  dns_config {
    namespace_id   = local.service_namespace_id
    routing_policy = "MULTIVALUE"

    dns_records {
      ttl  = 10
      type = "A"
    }
  }

  # HealthCheckCustomConfig FailureThreshold 1: ECS reports the task health. The argument is
  # deprecated (AWS always uses 1), but an empty block sends no HealthCheckCustomConfig at all,
  # and the next plan then replaces the service.
  health_check_custom_config {
    failure_threshold = 1
  }
}

resource "aws_ecs_service" "ontology" {
  name                    = "${local.name_prefix}-ontology-engine"
  cluster                 = aws_ecs_cluster.ontology.id
  task_definition         = aws_ecs_task_definition.ontology.arn
  desired_count           = var.ontology_desired_count
  launch_type             = "FARGATE"
  enable_ecs_managed_tags = false

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_controller {
    type = "ECS"
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  network_configuration {
    subnets          = local.private_subnet_ids
    security_groups  = [local.ecs_security_group]
    assign_public_ip = false
  }

  service_registries {
    registry_arn = aws_service_discovery_service.ontology.arn
  }

  # CloudFormation waits for the service to stabilize, failing the deploy when the circuit breaker
  # rolls it back.
  wait_for_steady_state = true

  # The AOSS data access policy and the task role's grants exist before the first task probes
  # OpenSearch (service.node.addDependency(ossDataAccessPolicy)).
  depends_on = [aws_iam_role_policy.task, aws_opensearchserverless_access_policy.ontology]
}

# deny_bedrock: the DenyBedrock aspect (infra/lib/aspects/deny-bedrock.ts) appends two Deny
# statements to every role's DefaultPolicy: all of Bedrock and AgentCore except the open embedding
# models, and everything but InvokeModel on those. They are the same for every role, so here they
# are one managed policy attached to each role, as in the sources root.

locals {
  # embeddingArns: OPEN_EMBEDDING_MODEL_IDS through modelArns (an inference profile also covers its
  # foundation model).
  open_embedding_arns = [
    "arn:aws:bedrock:*:${local.account_id}:inference-profile/us.cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0",
  ]

  stack_roles = {
    task      = aws_iam_role.task.name
    execution = aws_iam_role.execution.name
    api_proxy = aws_iam_role.api_proxy.name
  }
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
  for_each   = var.deny_bedrock ? local.stack_roles : {}
  role       = each.value
  policy_arn = aws_iam_policy.deny_bedrock[0].arn
}

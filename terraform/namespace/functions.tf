# The stack's Python functions: the namespace API and the roles, platform-roles and grants APIs
# (namespace-stack.ts), and the deletion pipeline's step functions and state machine
# (NamespaceDeletionPipeline in namespace-deletion-pipeline.ts). They share one bundlePython asset,
# built by the CDK into one zip per function (build-lambda-assets.mjs).

locals {
  zip_dir = "${path.module}/../build/namespace"
  # Read through fileset so `validate` (CI) passes without the zips; each function's precondition
  # fails `plan` until build-lambda-assets.mjs has built them.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/namespace: run `node terraform/scripts/build-lambda-assets.mjs namespace` before plan."

  # The action lists of the CDK's Table grants.
  ddb_read       = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"]
  ddb_write      = ["dynamodb:BatchWriteItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"]
  ddb_read_write = ["dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:ConditionCheckItem", "dynamodb:BatchWriteItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"]
  ddb_stream     = ["dynamodb:GetRecords", "dynamodb:GetShardIterator"]

  namespaces_table = [aws_dynamodb_table.namespaces.arn, "${aws_dynamodb_table.namespaces.arn}/index/*"]
  rrm_table        = [local.rrm_table_arn, "${local.rrm_table_arn}/index/*"]

  # grantReadData / grantReadWriteData: the item actions plus the stream actions.
  roles_read       = [{ Action = local.ddb_read, Effect = "Allow", Resource = [local.roles_table_arn] }, { Action = local.ddb_stream, Effect = "Allow", Resource = [local.roles_table_arn] }]
  roles_read_write = [{ Action = local.ddb_read_write, Effect = "Allow", Resource = [local.roles_table_arn] }, { Action = local.ddb_stream, Effect = "Allow", Resource = [local.roles_table_arn] }]
  rrm_read_write   = [{ Action = local.ddb_read_write, Effect = "Allow", Resource = local.rrm_table }, { Action = local.ddb_stream, Effect = "Allow", Resource = local.rrm_table }]

  # grantIdempotencyTable in infra/lib/utils/idempotency.ts.
  idempotency_grant = {
    Sid      = "IdempotencyRecords"
    Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
    Effect   = "Allow"
    Resource = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${local.idempotency_table}"
  }

  # The functions other than the namespace API (whose environment names the state machine). The
  # key is the construct id, which names the zip; path is the CDK construct path, which names the
  # role (as CloudFormation would, with a generated suffix).
  python_function_paths = {
    DeleteSourcesFn    = "DeletionPipelineDeleteSourcesFn"
    DeleteMetricsFn    = "DeletionPipelineDeleteMetricsFn"
    DeleteOntologyFn   = "DeletionPipelineDeleteOntologyFn"
    DeletePlatformFn   = "DeletionPipelineDeletePlatformFn"
    FinalizeFn         = "DeletionPipelineFinalizeFn"
    MarkFailedFn       = "DeletionPipelineMarkFailedFn"
    RolesApiFn         = "RolesApiFn"
    PlatformRolesApiFn = "PlatformRolesApiFn"
    GrantsApiFn        = "GrantsApiFn"
  }

  python_functions = {
    DeleteSourcesFn = {
      name    = "ns-deletion-sources"
      handler = "coa_control_plane.namespace.deletion_pipeline.delete_sources.handler"
      timeout = 600
      memory  = 256
      env = {
        SOURCES_API_FN_NAME = "${local.name_prefix}-sources-api"
        SOURCES_TABLE       = "${local.name_prefix}-sources"
        OSS_ENDPOINT        = data.aws_ssm_parameter.cdk["opensearch/endpoint"].insecure_value
        NAMESPACES_TABLE    = aws_dynamodb_table.namespaces.name
      }
    }
    DeleteMetricsFn = {
      name    = "ns-deletion-metrics"
      handler = "coa_control_plane.namespace.deletion_pipeline.delete_metrics.handler"
      timeout = 300
      memory  = 256
      env     = { METRIC_API_FN_NAME = "${local.name_prefix}-metric-api" }
    }
    DeleteOntologyFn = {
      name    = "ns-deletion-ontology"
      handler = "coa_control_plane.namespace.deletion_pipeline.delete_ontology.handler"
      timeout = 240
      memory  = 256
      env = {
        ONTOLOGY_BUCKET          = local.ontology_bucket_name
        ONTOLOGY_ENGINE_ENDPOINT = local.ontology_engine_endpoint
      }
    }
    DeletePlatformFn = {
      name    = "ns-deletion-platform"
      handler = "coa_control_plane.namespace.deletion_pipeline.delete_platform.handler"
      timeout = 120
      memory  = 256
      env = {
        NAMESPACES_TABLE             = aws_dynamodb_table.namespaces.name
        RESOURCE_ROLE_MAPPINGS_TABLE = local.rrm_table_name
        ROLES_TABLE                  = local.roles_table_name
        RESOURCE_PREFIX              = "${local.name_prefix}-"
        DATAZONE_DOMAIN_ID           = local.domain_id
        # DataZone authorizes DeleteProject for the project owner: the namespace API's role,
        # which called CreateProject.
        PROJECT_ACCESS_ROLE_ARN = aws_iam_role.namespace_api.arn
        VKG_CLUSTER_ARN         = local.vkg_cluster_arn
        CLOUD_MAP_NAMESPACE_ID  = data.aws_ssm_parameter.network["service-namespace-id"].insecure_value
      }
    }
    FinalizeFn = {
      name    = "ns-deletion-finalize"
      handler = "coa_control_plane.namespace.deletion_pipeline.finalize.handler"
      timeout = 30
      memory  = 256
      env     = { NAMESPACES_TABLE = aws_dynamodb_table.namespaces.name }
    }
    MarkFailedFn = {
      name    = "ns-deletion-mark-failed"
      handler = "coa_control_plane.namespace.deletion_pipeline.mark_failed.handler"
      timeout = 10
      memory  = 128
      env     = { NAMESPACES_TABLE = aws_dynamodb_table.namespaces.name }
    }
    RolesApiFn = {
      name    = "roles-api"
      handler = "coa_control_plane.roles.namespace_roles_handler.handler"
      timeout = 10
      memory  = 256
      env     = { ROLES_TABLE = local.roles_table_name, ALLOWED_ORIGIN = local.allowed_origin }
    }
    PlatformRolesApiFn = {
      name    = "platform-roles-api"
      handler = "coa_control_plane.roles.list_platform_roles_handler.handler"
      timeout = 5
      memory  = 256
      env     = { ROLES_TABLE = local.roles_table_name, ALLOWED_ORIGIN = local.allowed_origin }
    }
    GrantsApiFn = {
      name    = "grants-api"
      handler = "coa_control_plane.grants.grants_handler.handler"
      timeout = 10
      memory  = 256
      env = {
        ROLES_TABLE                  = local.roles_table_name
        RESOURCE_ROLE_MAPPINGS_TABLE = local.rrm_table_name
        ALLOWED_ORIGIN               = local.allowed_origin
        IDEMPOTENCY_TABLE            = local.idempotency_table
      }
    }
  }

  # Each role's DefaultPolicy statements, in the CDK's order.
  python_policies = {
    DeleteSourcesFn = [
      # Acts only on a namespace whose record says DELETING.
      { Action = "dynamodb:GetItem", Effect = "Allow", Resource = aws_dynamodb_table.namespaces.arn },
      { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = "arn:aws:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-sources-api" },
      # The namespace's XSRC_LOCK item and secret bindings, which no source delete removes.
      {
        Action    = ["dynamodb:DeleteItem", "dynamodb:BatchWriteItem", "dynamodb:Query"]
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["NS#*", "SECRETDEST#*"] } }
        Effect    = "Allow"
        Resource  = "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.name_prefix}-sources"
        Sid       = "NamespaceSourceRows"
      },
      # The data-access policy below must name the role too; either alone yields 403.
      { Action = "aoss:APIAccessAll", Effect = "Allow", Resource = "arn:aws:aoss:${var.aws_region}:${local.account_id}:collection/*" },
    ]
    DeleteMetricsFn = [
      { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = "arn:aws:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-metric-api" },
    ]
    DeleteOntologyFn = [{
      Action   = ["s3:DeleteObject", "s3:ListBucket"]
      Effect   = "Allow"
      Resource = ["arn:aws:s3:::${local.ontology_bucket_name}", "arn:aws:s3:::${local.ontology_bucket_name}/ontologies/*"]
    }]
    DeletePlatformFn = concat(local.rrm_read_write, local.roles_read_write, [
      # Acts only on a namespace whose record says DELETING.
      { Action = "dynamodb:GetItem", Effect = "Allow", Resource = aws_dynamodb_table.namespaces.arn },
      { Action = ["athena:DeleteWorkGroup", "athena:GetWorkGroup"], Effect = "Allow", Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/*" },
      { Action = "sts:AssumeRole", Effect = "Allow", Resource = aws_iam_role.namespace_api.arn },
      {
        Action    = ["ecs:DeleteService", "ecs:DescribeServices"]
        Condition = { ArnLike = { "ecs:cluster" = local.vkg_cluster_arn } }
        Effect    = "Allow"
        Resource  = "*"
      },
      # No resource type or cluster key: the handler deregisters only the namespace's own family.
      { Action = ["ecs:ListTaskDefinitions", "ecs:DeregisterTaskDefinition"], Effect = "Allow", Resource = "*" },
      # Delete the namespace's own per-namespace VKG task role (created by the reload Lambda) and
      # its inline policy. Scoped to the strict role-name prefix.
      {
        Action   = ["iam:ListRolePolicies", "iam:DeleteRolePolicy", "iam:DeleteRole"]
        Effect   = "Allow"
        Resource = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-vkg-task-*"
      },
      # /ecs/vkg-* is the unprefixed legacy name.
      {
        Action = "logs:DeleteLogGroup"
        Effect = "Allow"
        Resource = [
          "arn:aws:logs:${var.aws_region}:${local.account_id}:log-group:/ecs/${local.name_prefix}-vkg-*",
          "arn:aws:logs:${var.aws_region}:${local.account_id}:log-group:/ecs/vkg-*",
        ]
      },
      {
        Action   = ["servicediscovery:DeleteService", "servicediscovery:ListServices", "servicediscovery:ListInstances", "servicediscovery:DeregisterInstance"]
        Effect   = "Allow"
        Resource = "*"
      },
    ])
    FinalizeFn = [
      { Action = ["dynamodb:TransactWriteItems", "dynamodb:DeleteItem"], Effect = "Allow", Resource = aws_dynamodb_table.namespaces.arn },
      # Deletes only a namespace this execution is deleting.
      { Action = "dynamodb:GetItem", Effect = "Allow", Resource = aws_dynamodb_table.namespaces.arn },
    ]
    MarkFailedFn       = [{ Action = local.ddb_write, Effect = "Allow", Resource = local.namespaces_table }]
    RolesApiFn         = local.roles_read
    PlatformRolesApiFn = local.roles_read
    GrantsApiFn        = concat(local.roles_read, local.rrm_read_write, [local.idempotency_grant])
  }

  # CDK logical ids of the DefaultPolicy resources, kept as the inline policy names.
  python_policy_names = {
    DeleteSourcesFn    = "DeletionPipelineDeleteSourcesFnServiceRoleDefaultPolicy7430B375"
    DeleteMetricsFn    = "DeletionPipelineDeleteMetricsFnServiceRoleDefaultPolicy4C575FAE"
    DeleteOntologyFn   = "DeletionPipelineDeleteOntologyFnServiceRoleDefaultPolicy02C20EF3"
    DeletePlatformFn   = "DeletionPipelineDeletePlatformFnServiceRoleDefaultPolicyC67E249F"
    FinalizeFn         = "DeletionPipelineFinalizeFnServiceRoleDefaultPolicyB6D6810C"
    MarkFailedFn       = "DeletionPipelineMarkFailedFnServiceRoleDefaultPolicy6E26F29B"
    RolesApiFn         = "RolesApiFnServiceRoleDefaultPolicy61746EC3"
    PlatformRolesApiFn = "PlatformRolesApiFnServiceRoleDefaultPolicy46F10CAB"
    GrantsApiFn        = "GrantsApiFnServiceRoleDefaultPolicy44C0AB1B"
  }

  vpc_lambda_policies = ["AWSLambdaBasicExecutionRole", "AWSLambdaVPCAccessExecutionRole"]
}

# Namespace API (create, list, get, delete trigger).

resource "aws_iam_role" "namespace_api" {
  name_prefix = substr("${local.stack_name}-NamespaceApiFnServiceRole", 0, 38)
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } },
      # DeletePlatform assumes this role for datazone:DeleteProject (the trust side of the grant).
      { Action = "sts:AssumeRole", Effect = "Allow", Principal = { AWS = aws_iam_role.python["DeletePlatformFn"].arn } },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "namespace_api" {
  for_each   = toset(local.vpc_lambda_policies)
  role       = aws_iam_role.namespace_api.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.key}"
}

resource "aws_iam_role_policy" "namespace_api" {
  name = "NamespaceApiFnServiceRoleDefaultPolicy51E682C1"
  role = aws_iam_role.namespace_api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        { Action = local.ddb_read_write, Effect = "Allow", Resource = local.namespaces_table },
        { Action = local.ddb_stream, Effect = "Allow", Resource = local.namespaces_table },
        local.idempotency_grant,
      ],
      local.roles_read_write,
      local.rrm_read_write,
      [
        # Delete preconditions: sources still scanning and metric imports in progress.
        {
          Action = "dynamodb:Query"
          Effect = "Allow"
          Resource = [
            "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.name_prefix}-sources/index/ByNamespace",
            "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${local.name_prefix}-metric-import-jobs",
          ]
        },
        { Action = "dynamodb:TransactWriteItems", Effect = "Allow", Resource = [aws_dynamodb_table.namespaces.arn, local.roles_table_arn, local.rrm_table_arn] },
        # V2 domains require the wildcard: the project does not exist yet.
        { Action = ["datazone:CreateProject", "datazone:CreateProjectMembership", "datazone:DeleteProject"], Effect = "Allow", Resource = "*" },
        { Action = "iam:GetRole", Effect = "Allow", Resource = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-*" },
        {
          Action = "ssm:GetParameter"
          Effect = "Allow"
          Resource = [
            "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/smus/*",
            "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/query/*",
          ]
        },
        { Action = ["athena:CreateWorkGroup", "athena:GetWorkGroup", "athena:TagResource"], Effect = "Allow", Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/${local.name_prefix}-*" },
        # Read-time VKG health, scoped to the VKG cluster.
        {
          Action    = ["ecs:DescribeServices", "ecs:ListTasks", "ecs:DescribeTasks"]
          Condition = { ArnLike = { "ecs:cluster" = local.vkg_cluster_arn } }
          Effect    = "Allow"
          Resource  = "*"
        },
        { Action = "states:StartExecution", Effect = "Allow", Resource = aws_sfn_state_machine.deletion.arn },
        # Stops the execution a DELETE started when the DELETE loses its status race.
        { Action = "states:StopExecution", Effect = "Allow", Resource = "${replace(aws_sfn_state_machine.deletion.arn, ":stateMachine:", ":execution:")}:*" },
      ],
    )
  })
}

resource "aws_lambda_function" "namespace_api" {
  function_name    = "${local.name_prefix}-namespace-api"
  role             = aws_iam_role.namespace_api.arn
  runtime          = "python3.12"
  handler          = "coa_control_plane.namespace.namespace_api_handler.handler"
  filename         = "${local.zip_dir}/NamespaceApiFn.zip"
  source_code_hash = lookup(local.zip_hash, "NamespaceApiFn", null)
  timeout          = 15
  memory_size      = 256

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "NamespaceApiFn")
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
      NAMESPACES_TABLE             = aws_dynamodb_table.namespaces.name
      ROLES_TABLE                  = local.roles_table_name
      RESOURCE_ROLE_MAPPINGS_TABLE = local.rrm_table_name
      SOURCES_TABLE                = "${local.name_prefix}-sources"
      METRIC_IMPORT_JOBS_TABLE     = "${local.name_prefix}-metric-import-jobs"
      DATAZONE_DOMAIN_ID           = local.domain_id
      DATAZONE_PROJECT_PROFILE_ID  = awscc_datazone_project_profile.default.project_profile_id
      ALLOWED_ORIGIN               = local.allowed_origin
      PROJECT_ACCESS_ROLE_ARN_SSM  = "${local.ssm_prefix}/smus/dz-project-access-role-arn"
      ATHENA_RESULTS_BUCKET_SSM    = "${local.ssm_prefix}/query/athena-results-bucket"
      RESOURCE_PREFIX              = "${local.name_prefix}-"
      TAG_PREFIX                   = var.resource_prefix
      DELETION_STATE_MACHINE_ARN   = aws_sfn_state_machine.deletion.arn
      ONTOLOGY_ENGINE_ENDPOINT     = local.ontology_engine_endpoint
      VKG_CLUSTER_ARN              = local.vkg_cluster_arn
      IDEMPOTENCY_TABLE            = local.idempotency_table
    }, local.brand_env)
  }

  # CloudFormation creates the role and its policies first (DependsOn); Lambda needs the VPC access
  # policy to create the ENI.
  depends_on = [aws_iam_role_policy_attachment.namespace_api, aws_iam_role_policy.namespace_api]
}

# The other API functions and the deletion pipeline's steps.

resource "aws_iam_role" "python" {
  for_each           = local.python_function_paths
  name_prefix        = substr("${local.stack_name}-${each.value}ServiceRole", 0, 38)
  assume_role_policy = local.lambda_assume_role
}

resource "aws_iam_role_policy_attachment" "python" {
  for_each   = { for p in setproduct(keys(local.python_function_paths), local.vpc_lambda_policies) : "${p[0]}/${p[1]}" => p }
  role       = aws_iam_role.python[each.value[0]].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.value[1]}"
}

resource "aws_iam_role_policy" "python" {
  for_each = local.python_policies
  name     = local.python_policy_names[each.key]
  role     = aws_iam_role.python[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = each.value })
}

resource "aws_lambda_function" "python" {
  for_each         = local.python_functions
  function_name    = "${local.name_prefix}-${each.value.name}"
  role             = aws_iam_role.python[each.key].arn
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

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge(each.value.env, local.brand_env)
  }

  depends_on = [aws_iam_role_policy_attachment.python, aws_iam_role_policy.python]
}

# DeleteSources drops the namespace's GraphRAG doc-KG indexes (NsDeletionGraphragIndexAccess):
# scoped to those index names, never the ontology or metric indexes in the same collection.
locals {
  # aossName() in infra/lib/context.ts: past 32 characters, the first 25 without trailing dashes
  # plus "-" and the first 6 hex digits of the full name's SHA-256.
  graphrag_policy_full = "${local.name_prefix}-ns-del-graphrag"
  graphrag_policy_name = length(local.graphrag_policy_full) <= 32 ? local.graphrag_policy_full : "${replace(substr(local.graphrag_policy_full, 0, 25), "/-+$/", "")}-${substr(sha256(local.graphrag_policy_full), 0, 6)}"
  collection_name      = data.aws_ssm_parameter.cdk["opensearch/collection-name"].insecure_value
}

resource "aws_opensearchserverless_access_policy" "graphrag_index" {
  name        = local.graphrag_policy_name
  type        = "data"
  description = "Allows namespace deletion to drop GraphRAG doc-KG indexes"
  policy = jsonencode([{
    Rules = [{
      ResourceType = "index"
      Resource     = [for p in ["chunk", "topic", "statement"] : "index/${local.collection_name}/${p}_*"]
      Permission   = ["aoss:DescribeIndex", "aoss:DeleteIndex"]
    }]
    Principal = [aws_iam_role.python["DeleteSourcesFn"].arn]
  }])
}

# The deletion state machine: RecordExecution -> DeleteSources -> DeleteMetrics -> DeleteOntology ->
# DeletePlatform -> Finalize, each step retried, then caught into MarkFailed -> DeletionFailed.
# RecordExecution copies the execution's ARN to $.execution.arn: the steps act only for the
# execution the delete API recorded on the namespace.

locals {
  deletion_steps = [
    { state = "DeleteSources", fn = "DeleteSourcesFn", result = "sourcesResult" },
    { state = "DeleteMetrics", fn = "DeleteMetricsFn", result = "metricsResult" },
    { state = "DeleteOntology", fn = "DeleteOntologyFn", result = "ontologyResult" },
    { state = "DeletePlatform", fn = "DeletePlatformFn", result = "platformResult" },
    { state = "Finalize", fn = "FinalizeFn", result = "finalizeResult" },
  ]

  # The retry tasks.LambdaInvoke adds for transient Lambda service errors.
  lambda_service_retry = {
    ErrorEquals     = ["Lambda.ClientExecutionTimeoutException", "Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException"]
    IntervalSeconds = 2
    MaxAttempts     = 6
    BackoffRate     = 2
  }
}

resource "aws_iam_role" "state_machine" {
  name_prefix = substr("${local.stack_name}-DeletionPipelineStateMachineRole", 0, 38)
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "states.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "state_machine" {
  name = "DeletionPipelineStateMachineRoleDefaultPolicyC26DB919"
  role = aws_iam_role.state_machine.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [for fn in concat([for s in local.deletion_steps : s.fn], ["MarkFailedFn"]) : {
        Action   = "lambda:InvokeFunction"
        Effect   = "Allow"
        Resource = [aws_lambda_function.python[fn].arn, "${aws_lambda_function.python[fn].arn}:*"]
      }],
      # tracingEnabled.
      [{ Action = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"], Effect = "Allow", Resource = "*" }],
    )
  })
}

resource "aws_sfn_state_machine" "deletion" {
  name     = "${local.name_prefix}-namespace-deletion-pipeline"
  role_arn = aws_iam_role.state_machine.arn
  definition = jsonencode({
    StartAt = "RecordExecution"
    States = merge(
      {
        RecordExecution = {
          Type       = "Pass"
          ResultPath = "$.execution"
          Parameters = { "arn.$" = "$$.Execution.Id" }
          Next       = "DeleteSources"
        }
      },
      { for i, s in local.deletion_steps : s.state => merge(
        i < length(local.deletion_steps) - 1 ? { Next = local.deletion_steps[i + 1].state } : { End = true },
        {
          Retry = concat(
            [local.lambda_service_retry],
            s.state == "DeleteOntology" ? [{ ErrorEquals = ["OntologyTeardownNotConfigured"], MaxAttempts = 0 }] : [],
            [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 5, MaxAttempts = 3, BackoffRate = 2 }],
          )
          Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "MarkFailed" }]
          Type       = "Task"
          ResultPath = "$.${s.result}"
          Resource   = aws_lambda_function.python[s.fn].arn
        },
      ) },
      {
        MarkFailed = {
          Next       = "DeletionFailed"
          Retry      = [local.lambda_service_retry]
          Type       = "Task"
          ResultPath = "$.markFailedResult"
          Resource   = aws_lambda_function.python["MarkFailedFn"].arn
        }
        DeletionFailed = { Type = "Fail", Error = "NamespaceDeletionError", Cause = "Namespace deletion failed" }
      },
    )
    TimeoutSeconds = 3600
  })

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.state_machine]
}

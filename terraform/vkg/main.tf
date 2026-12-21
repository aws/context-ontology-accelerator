# VKG stack: the hand-maintained Terraform twin of infra/lib/stacks/services/vkg-stack.ts (the
# ECS cluster, the task definition the per-namespace VKG services reuse, the reload function and
# its triggers, monitoring and SSM parameters), pre-built image mode only. The reload function
# creates the per-namespace services at run time; they are not part of this root. Apply it after
# network, storage and eni-warm (the reload function is a VPC Lambda: the addDependency loop in
# infra/bin/app.ts).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-vkg"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "vkg"
  }

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function and container.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  ontology_bucket_name = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-name"].insecure_value
  ontology_bucket_arn  = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-arn"].insecure_value
  private_subnet_ids   = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  ecs_security_group   = data.aws_ssm_parameter.network["ecs-security-group-id"].insecure_value
  endpoint             = "http://vkg.${data.aws_ssm_parameter.network["service-namespace-name"].insecure_value}:${var.vkg_container_port}"

  # ContainerImage.fromEcrRepository(repo, vkgImageUri.split(":").pop() || "latest"): account and
  # region from the repository ARN, the tag from the URI. A digest URI (repo@sha256:<hex>) becomes
  # the tag <hex>, exactly as in the CDK.
  ecr_arn_parts     = split(":", var.ecr_repository_arn)
  image_tag         = reverse(split(":", var.vkg_image_uri))[0] != "" ? reverse(split(":", var.vkg_image_uri))[0] : "latest"
  image             = "${local.ecr_arn_parts[4]}.dkr.ecr.${local.ecr_arn_parts[3]}.${data.aws_partition.current.dns_suffix}/${var.ecr_repository_name}:${local.image_tag}"
  tag_may_be_reused = !strcontains(var.vkg_image_uri, "@sha256:")

  # Ontop heap: ~75% max / ~25% initial of task memory unless overridden, Spring Boot bound to
  # loopback (ontopBaseArgs in vkg-stack.ts).
  ontop_java_args = "${trimspace(var.ontop_java_args) != "" ? trimspace(var.ontop_java_args) : "-Xmx${max(512, floor(var.vkg_memory_mib * 3 / 4))}m -Xms${max(256, floor(var.vkg_memory_mib / 4))}m"} -Dserver.address=127.0.0.1"

  log_group_arn_base = "arn:aws:logs:${var.aws_region}:${local.account_id}:log-group"
  vkg_log_group_arns = ["${local.log_group_arn_base}:/ecs/${local.name_prefix}-vkg-*", "${local.log_group_arn_base}:/ecs/${local.name_prefix}-vkg-*:*"]

  ecs_tasks_assume_role = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" } }]
  })
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network and storage stacks (published by ../network and
# ../storage).

data "aws_ssm_parameter" "network" {
  for_each = toset(["private-subnet-ids", "ecs-security-group-id", "service-namespace-id", "service-namespace-name"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "storage" {
  for_each = toset(["ontology-artifacts-bucket-name", "ontology-artifacts-bucket-arn"])
  name     = "/${var.resource_prefix}/${var.env}/storage/${each.key}"
}

# ECS cluster and the task definition template.

resource "aws_ecs_cluster" "vkg" {
  name = "${local.name_prefix}-vkg-cluster"
}

# The default task and execution roles of ecs.FargateTaskDefinition. CloudFormation generates
# their names; Terraform generates the suffix after a prefix naming the stack and construct.
resource "aws_iam_role" "task" {
  name_prefix        = substr("${local.stack_name}-VkgTaskDefTaskRole", 0, 38)
  assume_role_policy = local.ecs_tasks_assume_role
}

# Per-namespace isolation (vkg-stack.ts). The template task role gets NO ontology access: each
# namespace's VKG task runs under its own role, created by the reload Lambda and scoped to
# ontologies/<ns>/latest/*. ECS task-role sessions cannot carry per-task principal tags, so a
# single tag-conditioned role cannot isolate namespaces. This permissions boundary caps every
# per-namespace role to read-only access on the ontology bucket; the reload Lambda's iam:CreateRole
# grant requires exactly this boundary (iam:PermissionsBoundary condition).
resource "aws_iam_policy" "vkg_task_boundary" {
  name        = "${local.name_prefix}-vkg-task-boundary"
  description = "Permissions boundary for per-namespace VKG task roles: read-only on the ontology bucket, nothing else."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OntologyObjectRead"
        Action   = "s3:GetObject"
        Effect   = "Allow"
        Resource = "${local.ontology_bucket_arn}/ontologies/*"
      },
      {
        Sid       = "OntologyBucketList"
        Action    = "s3:ListBucket"
        Effect    = "Allow"
        Resource  = local.ontology_bucket_arn
        Condition = { StringLike = { "s3:prefix" = ["ontologies/*"] } }
      },
    ]
  })
}

resource "aws_iam_role" "execution" {
  name_prefix        = substr("${local.stack_name}-VkgTaskDefExecutionRole", 0, 38)
  assume_role_policy = local.ecs_tasks_assume_role
}

resource "aws_iam_role_policy" "execution" {
  name = "VkgTaskDefExecutionRoleDefaultPolicyDA0900E9"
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
      # CreateLogGroup: awslogs-create-group recreates a deleted per-namespace group.
      {
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Effect   = "Allow"
        Resource = local.vkg_log_group_arns
      },
      # Revisions registered before log groups carried the deployment prefix (/ecs/vkg-<ns>).
      {
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Effect   = "Allow"
        Resource = ["${local.log_group_arn_base}:/ecs/vkg-*", "${local.log_group_arn_base}:/ecs/vkg-*:*"]
      },
    ]
  })
}

# ecs.LogDrivers.awsLogs creates an unnamed group, retained on delete (DeletionPolicy Retain), with
# no retention. skip_destroy keeps it on destroy the same way.
resource "aws_cloudwatch_log_group" "container" {
  name_prefix  = "${local.stack_name}-VkgTaskDefOntopContainerLogGroup-"
  skip_destroy = true
}

resource "aws_ecs_task_definition" "vkg" {
  family                   = "${local.name_prefix}-vkg-service"
  cpu                      = tostring(var.vkg_cpu)
  memory                   = tostring(var.vkg_memory_mib)
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  task_role_arn            = aws_iam_role.task.arn
  execution_role_arn       = aws_iam_role.execution.arn

  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  container_definitions = jsonencode([{
    name      = "${local.name_prefix}-ontop"
    image     = local.image
    essential = true
    environment = [for k, v in merge({
      ONTOLOGY_BUCKET = local.ontology_bucket_name
      ONTOLOGY_PREFIX = "ontologies/"
      ENDPOINT_PORT   = tostring(var.vkg_container_port)
      ONTOP_JAVA_ARGS = local.ontop_java_args
    }, local.brand_env) : { name = k, value = v }]
    portMappings = [{ containerPort = var.vkg_container_port, protocol = "tcp" }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.container.name
        "awslogs-stream-prefix" = "vkg"
        "awslogs-region"        = var.aws_region
      }
    }
    healthCheck = {
      command     = ["CMD-SHELL", "curl -sf http://localhost:${var.vkg_container_port}/health || exit 1"]
      interval    = 30
      timeout     = 10
      retries     = 5
      startPeriod = 180
    }
  }])
}

# SSM: the VKG image URI, the reload function's source of truth.
resource "aws_ssm_parameter" "container_image" {
  name        = "/${var.resource_prefix}/vkg/container-image"
  description = "Latest VKG container image URI (updated by CDK deploy)"
  type        = "String"
  value       = local.image
}

# Ontology reload function (EventBridge -> Lambda -> ECS).

# Code.fromAsset("lambda/vkg-reload"): a plain directory, zipped as is.
data "archive_file" "reload" {
  type        = "zip"
  source_dir  = "${path.module}/../../infra/lambda/vkg-reload"
  output_path = "${path.module}/build/vkg-reload.zip"
}

resource "aws_iam_role" "reload" {
  name_prefix = substr("${local.stack_name}-VkgReloadFnServiceRole", 0, 38)
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

# ManagedPolicyArns of the role: basic execution, plus VPC access because the function is in the VPC.
resource "aws_iam_role_policy_attachment" "reload" {
  for_each   = toset(["AWSLambdaBasicExecutionRole", "AWSLambdaVPCAccessExecutionRole"])
  role       = aws_iam_role.reload.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.key}"
}

# The addToRolePolicy statements of vkg-stack.ts, in order.
resource "aws_iam_role_policy" "reload" {
  name = "VkgReloadFnServiceRoleDefaultPolicy71B02210"
  role = aws_iam_role.reload.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action   = ["ecs:UpdateService", "ecs:DescribeServices", "ecs:CreateService"]
        Effect   = "Allow"
        Resource = "arn:aws:ecs:${var.aws_region}:${local.account_id}:service/${aws_ecs_cluster.vkg.name}/*"
      },
      # ListServices and ListTasks have no resource type; scoped to this cluster by ecs:cluster.
      {
        Action    = "ecs:ListServices"
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.vkg.arn } }
        Effect    = "Allow"
        Resource  = "*"
      },
      {
        Action    = "ecs:ListTasks"
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.vkg.arn } }
        Effect    = "Allow"
        Resource  = "*"
      },
      {
        Action   = "ecs:DescribeTasks"
        Effect   = "Allow"
        Resource = "arn:aws:ecs:${var.aws_region}:${local.account_id}:task/${aws_ecs_cluster.vkg.name}/*"
      },
      # The digest a reused tag points at.
      { Action = "ecr:DescribeImages", Effect = "Allow", Resource = var.ecr_repository_arn },
      # The sweep invokes this function once per namespace. The ARN is built from the name: the
      # function's own ARN would make this policy depend on the function, which waits for it.
      { Action = "lambda:InvokeFunction", Effect = "Allow", Resource = "arn:aws:lambda:${var.aws_region}:${local.account_id}:function:${local.name_prefix}-vkg-reload" },
      {
        Action   = ["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition", "ecs:ListTaskDefinitions", "ecs:DeregisterTaskDefinition"]
        Effect   = "Allow"
        Resource = "*"
      },
      {
        Action    = "iam:PassRole"
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
        Effect    = "Allow"
        Resource  = [aws_iam_role.execution.arn, "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-vkg-task-*"]
      },
      # Create each namespace's own task role. The boundary condition means a created role can
      # never exceed the read-only ontology boundary above.
      {
        Sid       = "CreateVkgTaskRole"
        Action    = "iam:CreateRole"
        Condition = { StringEquals = { "iam:PermissionsBoundary" = aws_iam_policy.vkg_task_boundary.arn } }
        Effect    = "Allow"
        Resource  = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-vkg-task-*"
      },
      # CreateRole with tags is also authorized as iam:TagRole, whose request has no
      # iam:PermissionsBoundary key, so TagRole cannot share the statement above. Only the two
      # tags the Lambda writes; nothing grants access by them.
      {
        Sid       = "TagVkgTaskRole"
        Action    = "iam:TagRole"
        Condition = { "ForAllValues:StringEquals" = { "aws:TagKeys" = ["component", "namespace"] } }
        Effect    = "Allow"
        Resource  = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-vkg-task-*"
      },
      # Attach the namespace-scoped inline policy to a per-namespace task role (the deletion
      # pipeline deletes the role on teardown, not this Lambda).
      {
        Sid      = "ManageVkgTaskRolePolicy"
        Action   = ["iam:PutRolePolicy", "iam:GetRole"]
        Effect   = "Allow"
        Resource = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-vkg-task-*"
      },
      { Action = ["servicediscovery:CreateService", "servicediscovery:ListServices"], Effect = "Allow", Resource = "*" },
      {
        Action   = ["application-autoscaling:RegisterScalableTarget", "application-autoscaling:PutScalingPolicy"]
        Effect   = "Allow"
        Resource = "arn:aws:application-autoscaling:${var.aws_region}:${local.account_id}:scalable-target/*"
      },
      # A reload checks for existing scaling first; neither action has a resource type.
      {
        Action   = ["application-autoscaling:DescribeScalableTargets", "application-autoscaling:DescribeScalingPolicies"]
        Effect   = "Allow"
        Resource = "*"
      },
      # The first RegisterScalableTarget in an account creates this service-linked role with the
      # caller's permissions. Not an aws_iam_service_linked_role: that fails where the role exists.
      {
        Action    = "iam:CreateServiceLinkedRole"
        Condition = { StringEquals = { "iam:AWSServiceName" = "ecs.application-autoscaling.amazonaws.com" } }
        Effect    = "Allow"
        Resource  = "arn:aws:iam::${local.account_id}:role/aws-service-role/ecs.application-autoscaling.amazonaws.com/AWSServiceRoleForApplicationAutoScaling_ECSService"
      },
      # Target tracking creates its alarms with the caller's permissions first.
      {
        Action   = ["cloudwatch:PutMetricAlarm", "cloudwatch:DescribeAlarms", "cloudwatch:DeleteAlarms"]
        Effect   = "Allow"
        Resource = "arn:aws:cloudwatch:${var.aws_region}:${local.account_id}:alarm:TargetTracking-service/${aws_ecs_cluster.vkg.name}/${local.name_prefix}-vkg-*"
      },
      { Action = ["logs:CreateLogGroup", "logs:PutRetentionPolicy"], Effect = "Allow", Resource = local.vkg_log_group_arns },
      # Retention on the unprefixed legacy group.
      { Action = "logs:PutRetentionPolicy", Effect = "Allow", Resource = "${local.log_group_arn_base}:/ecs/vkg-*" },
      # vkgImageParam.grantRead(reloadFn).
      {
        Action   = ["ssm:DescribeParameters", "ssm:GetParameters", "ssm:GetParameter", "ssm:GetParameterHistory"]
        Effect   = "Allow"
        Resource = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${aws_ssm_parameter.container_image.name}"
      },
      # Lists ontologies/{ns}/latest/ (ListObjectsV2 is authorized as s3:ListBucket) to choose
      # between a reload and a scale to zero, and in a sweep whether the tasks predate those files.
      {
        Action    = "s3:ListBucket"
        Condition = { StringLike = { "s3:prefix" = ["ontologies/*/latest/*"] } }
        Effect    = "Allow"
        Resource  = local.ontology_bucket_arn
      },
      # PutMetricData has no resource-level scoping; restricted by metric namespace.
      {
        Action    = "cloudwatch:PutMetricData"
        Condition = { StringEquals = { "cloudwatch:namespace" = "COA/VKG" } }
        Effect    = "Allow"
        Resource  = "*"
      },
    ]
  })
}

# logRetention ONE_MONTH: the CDK's Custom::LogRetention (and its provider function) sets the
# retention on the function's group and leaves the group on delete; skip_destroy does the same.
resource "aws_cloudwatch_log_group" "reload" {
  name              = "/aws/lambda/${local.name_prefix}-vkg-reload"
  retention_in_days = 30
  skip_destroy      = true
}

resource "aws_lambda_function" "reload" {
  function_name    = "${local.name_prefix}-vkg-reload"
  role             = aws_iam_role.reload.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  filename         = data.archive_file.reload.output_path
  source_code_hash = data.archive_file.reload.output_base64sha256
  timeout          = 120
  # resolveLambdaReservedConcurrency: 0 omits the reservation (-1 in Terraform; 0 would throttle).
  reserved_concurrent_executions = var.lambda_reserved_concurrency == 0 ? -1 : var.lambda_reserved_concurrency

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.ecs_security_group]
  }

  environment {
    variables = merge({
      CLUSTER_ARN                = aws_ecs_cluster.vkg.arn
      RESOURCE_PREFIX            = local.name_prefix
      CLOUD_MAP_NAMESPACE_ID     = data.aws_ssm_parameter.network["service-namespace-id"].insecure_value
      VKG_EXECUTION_ROLE_ARN     = aws_iam_role.execution.arn
      VKG_TASK_ROLE_BOUNDARY_ARN = aws_iam_policy.vkg_task_boundary.arn
      ONTOLOGY_BUCKET            = local.ontology_bucket_name
      PRIVATE_SUBNET_IDS         = join(",", local.private_subnet_ids)
      ECS_SECURITY_GROUP_ID      = local.ecs_security_group
      VKG_IMAGE_PARAM_NAME       = aws_ssm_parameter.container_image.name
      VKG_TASK_CPU               = tostring(var.vkg_cpu)
      VKG_TASK_MEMORY            = tostring(var.vkg_memory_mib)
      VKG_ONTOP_JAVA_ARGS        = local.ontop_java_args
    }, local.brand_env)
  }

  # CloudFormation creates the role and its policies first (DependsOn); Lambda needs the VPC access
  # policy to create the ENI. The log group exists before the function writes to it.
  depends_on = [aws_iam_role_policy_attachment.reload, aws_iam_role_policy.reload, aws_cloudwatch_log_group.reload]
}

# Matches only this deployment's own event source: the default bus is shared by every deployment
# in the account and region. ontology-engine emits ontology.deployed when a version is deployed
# (or the induced ontology is deleted); ontology.published is the event from before ontology
# versions, kept for one release so an older ontology-engine task still triggers a reload.
resource "aws_cloudwatch_event_rule" "ontology_published" {
  name = "${local.name_prefix}-ontology-reload"
  event_pattern = jsonencode({
    source        = ["${local.event_prefix}.ontology"]
    "detail-type" = ["ontology.deployed", "ontology.published"]
  })
}

resource "aws_cloudwatch_event_target" "ontology_published" {
  rule      = aws_cloudwatch_event_rule.ontology_published.name
  target_id = "Target0"
  arn       = aws_lambda_function.reload.arn

  retry_policy {
    maximum_event_age_in_seconds = 300
    maximum_retry_attempts       = 2
  }
}

resource "aws_lambda_permission" "ontology_published" {
  statement_id  = "AllowEventRuleOntologyPublished"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reload.arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.ontology_published.arn
}

# Weekly sweep: reconcile every per-namespace service to the image in SSM.
resource "aws_cloudwatch_event_rule" "sweep" {
  name                = "${local.name_prefix}-vkg-reload-sweep"
  schedule_expression = "rate(7 days)"
}

resource "aws_cloudwatch_event_target" "sweep" {
  rule      = aws_cloudwatch_event_rule.sweep.name
  target_id = "Target0"
  arn       = aws_lambda_function.reload.arn
  input     = jsonencode({ sweep = true })
}

resource "aws_lambda_permission" "sweep" {
  statement_id  = "AllowEventRuleVkgReloadSweep"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reload.arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.sweep.arn
}

# Deploy-time rollout. Replaces the AwsCustomResource VkgImageRollout (its provider function,
# role, policy and log group): an asynchronous (InvocationType Event) sweep after an apply that
# may have changed the image, so a slow or failing rollout never fails the apply.
# aws_lambda_invocation invokes synchronously only, hence the CLI.
#
# The CDK forces a run on every deploy of a reusable tag (a per-synth deployId); here a reusable
# tag reruns when the digest it points at changes (aws_ecr_image at plan time), so a re-apply of
# an unchanged image is no run instead of a no-op sweep, and plans stay empty.
data "aws_ecr_image" "vkg" {
  count           = local.tag_may_be_reused ? 1 : 0
  registry_id     = local.ecr_arn_parts[4]
  repository_name = var.ecr_repository_name
  image_tag       = local.image_tag
}

resource "terraform_data" "image_rollout" {
  triggers_replace = {
    image  = local.image
    digest = local.tag_may_be_reused ? data.aws_ecr_image.vkg[0].image_digest : ""
    # The CDK payload's reconcile key: bump when the sweep must reach existing namespaces on an
    # apply whose image is unchanged. 1 = add missing auto-scaling, 2 = move each service onto
    # its own task role.
    reconcile = 2
  }

  provisioner "local-exec" {
    command = "aws lambda invoke --region \"$REGION\" --function-name \"$FUNCTION\" --invocation-type Event --cli-binary-format raw-in-base64-out --payload \"$PAYLOAD\" /dev/null"
    environment = {
      REGION   = var.aws_region
      FUNCTION = aws_lambda_function.reload.function_name
      PAYLOAD  = jsonencode({ sweep = true, trigger = "deploy", image = local.image })
    }
  }

  # The handler reads the image from SSM, and the sweep registers revisions that log through the
  # execution role's grants (imageRollout.node.addDependency in vkg-stack.ts).
  depends_on = [
    aws_ssm_parameter.container_image,
    aws_lambda_function.reload,
    aws_iam_role_policy.reload,
    aws_iam_role_policy.execution,
  ]
}

# Monitoring: SclMonitoring.monitorClusterCpuMem (infra/lib/constructs/monitoring.ts). The app
# passes no alarm action, so the alarms have none.

resource "aws_cloudwatch_dashboard" "vkg" {
  dashboard_name = local.stack_name
  dashboard_body = jsonencode({
    start          = "-PT8H"
    periodOverride = "inherit"
    widgets = [
      { type = "text", width = 24, height = 1, x = 0, y = 0, properties = { markdown = "### vkg-cluster" } },
      {
        type = "metric", width = 12, height = 5, x = 0, y = 1
        properties = {
          view        = "timeSeries"
          title       = "vkg Cluster CPU"
          region      = var.aws_region
          metrics     = [["AWS/ECS", "CPUUtilization", "ClusterName", aws_ecs_cluster.vkg.name, { stat = "Maximum" }]]
          annotations = { horizontal = [{ label = "CPUUtilization > 90 for 3 datapoints within 15 minutes", value = 90, yAxis = "left" }] }
          yAxis       = {}
        }
      },
      {
        type = "metric", width = 12, height = 5, x = 12, y = 1
        properties = {
          view        = "timeSeries"
          title       = "vkg Cluster Memory"
          region      = var.aws_region
          metrics     = [["AWS/ECS", "MemoryUtilization", "ClusterName", aws_ecs_cluster.vkg.name]]
          annotations = { horizontal = [{ label = "MemoryUtilization > 90 for 3 datapoints within 15 minutes", value = 90, yAxis = "left" }] }
          yAxis       = {}
        }
      },
    ]
  })
}

resource "aws_cloudwatch_metric_alarm" "cluster" {
  for_each = {
    cpu    = { metric = "CPUUtilization", statistic = "Maximum" }
    memory = { metric = "MemoryUtilization", statistic = "Average" }
  }

  alarm_name          = "${local.stack_name}-vkg-cluster-vkg-${each.key}-high-Warning"
  alarm_description   = "Threshold of 90 has been breached."
  namespace           = "AWS/ECS"
  metric_name         = each.value.metric
  dimensions          = { ClusterName = aws_ecs_cluster.vkg.name }
  statistic           = each.value.statistic
  period              = 300
  threshold           = 90
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  actions_enabled     = true
}

# The reload function's undimensioned ReloadFailed roll-up; a metric alarm cannot use SEARCH().
resource "aws_cloudwatch_metric_alarm" "reload_failed" {
  alarm_name          = "${local.name_prefix}-vkg-reload-failed"
  alarm_description   = "VKG ontology reload failed — the namespace may be serving stale or unavailable results"
  namespace           = "COA/VKG"
  metric_name         = "ReloadFailed"
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# A namespace whose auto-scaling could not be configured stays at one task; the reload itself
# succeeds, so this is separate from ReloadFailed.
resource "aws_cloudwatch_metric_alarm" "autoscaling_failed" {
  alarm_name          = "${local.name_prefix}-vkg-autoscaling-failed"
  alarm_description   = "VKG auto-scaling could not be configured for a namespace, so its service stays at one task. See autoscaling_failed in the vkg-reload logs."
  namespace           = "COA/VKG"
  metric_name         = "AutoScalingFailed"
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# The SSM parameters the CDK stack writes (`${ssmPrefix}/...`, no env segment).

resource "aws_ssm_parameter" "cluster_arn" {
  name        = "/${var.resource_prefix}/vkg/cluster-arn"
  description = "VKG ECS cluster ARN"
  type        = "String"
  value       = aws_ecs_cluster.vkg.arn
}

resource "aws_ssm_parameter" "endpoint" {
  name        = "/${var.resource_prefix}/vkg/endpoint"
  description = "VKG endpoint pattern (per-namespace services resolve as vkg-{ns}.domain:port)"
  type        = "String"
  value       = local.endpoint
}

# Terraform-only: published for other Terraform roots; CDK passes this as a CloudFormation export
# (the namespace stack's vkgClusterArn in infra/bin/app.ts).
resource "aws_ssm_parameter" "export" {
  for_each = {
    "cluster-arn" = { value = aws_ecs_cluster.vkg.arn, description = "VKG ECS cluster ARN" }
  }

  name        = "/${var.resource_prefix}/${var.env}/vkg/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

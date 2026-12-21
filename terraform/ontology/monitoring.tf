# Monitoring: SclMonitoring.monitorFargateService and monitorTable (infra/lib/constructs/monitoring.ts,
# cdk-monitoring-constructs), the memory and OOM alarms, the OOM event rule and the induction
# dashboard. The app passes no alarm action, so the alarms have none.

locals {
  # The monitoring facade's alarm and dashboard prefix: prefixed("ontology").
  monitoring_prefix = "${local.name_prefix}-ontology"
  table_name        = aws_dynamodb_table.ontology_engine.name
  ecs_dimensions    = ["ClusterName", aws_ecs_cluster.ontology.name, "ServiceName", aws_ecs_service.ontology.name]

  dynamodb_error_operations = ["GetItem", "BatchGetItem", "Scan", "Query", "GetRecords", "PutItem", "DeleteItem", "UpdateItem", "BatchWriteItem"]
  dynamodb_error_expression = join("+", [for op in local.dynamodb_error_operations : "systemError${op}"])
}

# Fargate service alarms: average CPU and memory above 90% for 3 of 3 five-minute periods.
resource "aws_cloudwatch_metric_alarm" "service" {
  for_each = {
    CPU    = { metric = "CPUUtilization", label = "Cluster CPU Utilization Average", description = "The CPU usage is too high." }
    Memory = { metric = "MemoryUtilization", label = "Cluster Memory Utilization Average", description = "The memory usage is too high." }
  }

  alarm_name          = "${local.monitoring_prefix}-OntologyService-${each.key}-Usage-Warning"
  alarm_description   = each.value.description
  comparison_operator = "GreaterThanThreshold"
  threshold           = 90
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "missing"
  actions_enabled     = true

  metric_query {
    id          = "m1"
    label       = each.value.label
    return_data = true
    metric {
      namespace   = "AWS/ECS"
      metric_name = each.value.metric
      dimensions  = { ClusterName = aws_ecs_cluster.ontology.name, ServiceName = aws_ecs_service.ontology.name }
      period      = 300
      stat        = "Average"
    }
  }
}

# Table alarms: read and write throttles above 1 for 3 of 3 periods.
resource "aws_cloudwatch_metric_alarm" "table_throttles" {
  for_each = {
    Read  = { id = "readThrottles", metric = "ReadThrottleEvents" }
    Write = { id = "writeThrottles", metric = "WriteThrottleEvents" }
  }

  alarm_name          = "${local.monitoring_prefix}-${local.table_name}-${each.key}-Throttled-Events-Warning"
  alarm_description   = "${each.key} throttled events above threshold."
  comparison_operator = "GreaterThanThreshold"
  threshold           = 1
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  actions_enabled     = true

  metric_query {
    id          = "expr_1"
    label       = each.key
    expression  = "FILL(${each.value.id},0)"
    return_data = true
  }
  metric_query {
    id          = each.value.id
    label       = each.key
    return_data = false
    metric {
      namespace   = "AWS/DynamoDB"
      metric_name = each.value.metric
      dimensions  = { TableName = local.table_name }
      period      = 300
      stat        = "Sum"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "table_system_errors" {
  alarm_name          = "${local.monitoring_prefix}-${local.table_name}-SystemError-Count-Warning"
  alarm_description   = "SystemError count is too high."
  comparison_operator = "GreaterThanThreshold"
  threshold           = 1
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  actions_enabled     = true

  metric_query {
    id          = "expr_1"
    label       = "System Errors"
    expression  = local.dynamodb_error_expression
    return_data = true
  }

  dynamic "metric_query" {
    for_each = local.dynamodb_error_operations
    content {
      id          = "systemError${metric_query.value}"
      return_data = false
      metric {
        namespace   = "AWS/DynamoDB"
        metric_name = "SystemErrors"
        dimensions  = { Operation = metric_query.value, TableName = local.table_name }
        period      = 300
        stat        = "Sum"
      }
    }
  }
}

# Pre-OOM ramp: Maximum memory at 85% in one minute, below the facade's 90% Average.
resource "aws_cloudwatch_metric_alarm" "memory_high" {
  alarm_name          = "${local.name_prefix}-ontology-memory-high"
  alarm_description   = "Ontology induction task memory >= 85% — pre-OOM ramp; the 32GB task exit-137'd once at 100%"
  namespace           = "AWS/ECS"
  metric_name         = "MemoryUtilization"
  dimensions          = { ClusterName = aws_ecs_cluster.ontology.name, ServiceName = aws_ecs_service.ontology.name }
  statistic           = "Maximum"
  period              = 60
  threshold           = 85
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# A SIGKILL runs no exception handler, so the app's own metric never fires: the ECS Task State
# Change event of an OOM stop goes to a log group, and a metric filter counts it.
resource "aws_cloudwatch_log_group" "oom_events" {
  name              = "/aws/events/${local.name_prefix}-ontology-oom"
  retention_in_days = 30
}

resource "aws_cloudwatch_event_rule" "oom" {
  name        = "${local.name_prefix}-ontology-oom"
  description = "Ontology induction ECS task stopped by OOM (OutOfMemory reason, or an essential container that exited 137)"
  event_pattern = jsonencode({
    source        = ["aws.ecs"]
    "detail-type" = ["ECS Task State Change"]
    detail = {
      clusterArn = [aws_ecs_cluster.ontology.arn]
      lastStatus = ["STOPPED"]
      # Exit 137 alone is any SIGKILL, including a stop-timeout kill during a deploy; it counts only
      # when the essential container died on its own.
      "$or" = [
        { stoppedReason = [{ wildcard = "*OutOfMemory*" }] },
        { containers = { reason = [{ wildcard = "*OutOfMemory*" }] } },
        { stopCode = ["EssentialContainerExited"], containers = { exitCode = [137] } },
      ]
    }
  })
}

resource "aws_cloudwatch_event_target" "oom" {
  rule      = aws_cloudwatch_event_rule.oom.name
  target_id = "Target0"
  arn       = aws_cloudwatch_log_group.oom_events.arn
}

# targets.CloudWatchLogGroup's resource policy letting EventBridge write the group. The CDK puts it
# with an AwsCustomResource (Custom::CloudwatchLogResourcePolicy, its provider function and role);
# the native resource replaces both, under the name the custom resource puts the policy under.
locals {
  # The CDK's unique id of a construct directly under the stack (makeUniqueId): the path's
  # alphanumerics plus the first 8 hex digits, upper case, of its MD5.
  stack_id             = replace(local.stack_name, "/[^A-Za-z0-9]/", "")
  log_policy_construct = "EventsLogGroupPolicy${local.stack_id}OntologyTaskOomRule${upper(substr(md5("${local.stack_name}/OntologyTaskOomRule"), 0, 8))}"
}

resource "aws_cloudwatch_log_resource_policy" "oom_events" {
  policy_name = "${local.stack_id}${local.log_policy_construct}${upper(substr(md5("${local.stack_name}/${local.log_policy_construct}"), 0, 8))}"
  policy_document = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = ["logs:PutLogEvents", "logs:CreateLogStream"]
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Resource  = "${aws_cloudwatch_log_group.oom_events.arn}:*"
    }]
  })
}

# Every event in the group is an OOM stop (the rule filtered), so every event counts 1. unit "None":
# the aws provider always sends a unit, and CloudWatch treats None as none, which the CDK leaves unset.
resource "aws_cloudwatch_log_metric_filter" "oom" {
  name           = "${local.name_prefix}-ontology-OomEventMetricFilter"
  log_group_name = aws_cloudwatch_log_group.oom_events.name
  pattern        = ""

  metric_transformation {
    namespace     = "COA/Ontology"
    name          = "InductionTaskOOMKilled"
    value         = "1"
    default_value = "0"
    unit          = "None"
  }
}

resource "aws_cloudwatch_metric_alarm" "oom_killed" {
  alarm_name          = "${local.name_prefix}-ontology-oom-killed"
  alarm_description   = "An ontology induction ECS task was OOM-killed (exit 137) — right-size memory or shard the workload"
  namespace           = "COA/Ontology"
  metric_name         = "InductionTaskOOMKilled"
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# A failed grant read answers 503, which the proxy's 5xx metrics do not explain: counted from the log.
resource "aws_cloudwatch_log_metric_filter" "proxy_grant_read_failed" {
  name           = "${local.name_prefix}-ontology-ProxyGrantReadFailedFilter"
  log_group_name = aws_cloudwatch_log_group.api_proxy.name
  pattern        = "{ $.event = \"metric_grant_read_failed\" }"

  metric_transformation {
    namespace = "COA/OntologyProxy"
    name      = "MetricGrantReadFailed"
    value     = "1"
    unit      = "None"
  }
}

resource "aws_cloudwatch_metric_alarm" "proxy_grant_read_failed" {
  alarm_name          = "${local.name_prefix}-ontology-proxy-grant-read-failed"
  alarm_description   = "The ontology API proxy could not read a caller's allowedMetrics grant (ResourceRoleMappings) and answered 503. Search the ApiProxyFn log for metric_grant_read_failed."
  namespace           = "COA/OntologyProxy"
  metric_name         = "MetricGrantReadFailed"
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# The monitoring facade's dashboard: the Fargate service and the table.
resource "aws_cloudwatch_dashboard" "monitoring" {
  dashboard_name = local.monitoring_prefix
  dashboard_body = jsonencode({
    start          = "-PT8H"
    periodOverride = "inherit"
    widgets = [
      { type = "text", width = 24, height = 1, x = 0, y = 0, properties = { markdown = "### Fargate Service **OntologyService**" } },
      { type = "metric", width = 8, height = 5, x = 0, y = 1, properties = {
        view   = "timeSeries"
        title  = "CPU Utilization"
        region = var.aws_region
        metrics = [
          concat(["AWS/ECS", "CPUUtilization"], local.ecs_dimensions, [{ label = "Cluster CPU Utilization Average" }]),
          concat(["AWS/ECS", "CPUUtilization"], local.ecs_dimensions, [{ label = "Cluster CPU Utilization p100", stat = "p100" }]),
        ]
        annotations = { horizontal = [{ label = "Cluster CPU Utilization Average > 90 for 3 datapoints within 15 minutes", value = 90, yAxis = "left" }] }
        yAxis       = { left = { min = 0, max = 100, label = "%", showUnits = false } }
      } },
      { type = "metric", width = 8, height = 5, x = 8, y = 1, properties = {
        view   = "timeSeries"
        title  = "Memory Utilization"
        region = var.aws_region
        metrics = [
          concat(["AWS/ECS", "MemoryUtilization"], local.ecs_dimensions, [{ label = "Cluster Memory Utilization Average" }]),
          concat(["AWS/ECS", "MemoryUtilization"], local.ecs_dimensions, [{ label = "Cluster Memory Utilization p100", stat = "p100" }]),
        ]
        annotations = { horizontal = [{ label = "Cluster Memory Utilization Average > 90 for 3 datapoints within 15 minutes", value = 90, yAxis = "left" }] }
        yAxis       = { left = { min = 0, max = 100, label = "%", showUnits = false } }
      } },
      { type = "metric", width = 8, height = 5, x = 16, y = 1, properties = {
        view    = "timeSeries"
        title   = "Task Count"
        region  = var.aws_region
        metrics = [concat(["ECS/ContainerInsights", "RunningTaskCount"], local.ecs_dimensions, [{ label = "Running Tasks" }])]
        yAxis   = { left = { min = 0, label = "Count", showUnits = false } }
      } },
      { type = "text", width = 24, height = 1, x = 0, y = 6, properties = {
        markdown = "### Dynamo Table **[${local.table_name}](https://${var.aws_region}.console.aws.amazon.com/dynamodb/home?region=${var.aws_region}#tables:selected=${local.table_name})**"
      } },
      { type = "metric", width = 6, height = 3, x = 0, y = 7, properties = {
        view   = "timeSeries"
        title  = "Read Usage"
        region = var.aws_region
        metrics = [
          [{ label = "Consumed", expression = "consumed_rcu_sum/PERIOD(consumed_rcu_sum)" }],
          ["AWS/DynamoDB", "ConsumedReadCapacityUnits", "TableName", local.table_name, { id = "consumed_rcu_sum", visible = false, stat = "Sum" }],
        ]
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      } },
      { type = "metric", width = 6, height = 3, x = 0, y = 10, properties = {
        view   = "timeSeries"
        title  = "Write Usage"
        region = var.aws_region
        metrics = [
          [{ label = "Consumed", expression = "consumed_wcu_sum/PERIOD(consumed_wcu_sum)" }],
          ["AWS/DynamoDB", "ConsumedWriteCapacityUnits", "TableName", local.table_name, { id = "consumed_wcu_sum", visible = false, stat = "Sum" }],
        ]
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      } },
      { type = "metric", width = 9, height = 6, x = 6, y = 7, properties = {
        view    = "timeSeries"
        title   = "Latency (Average)"
        region  = var.aws_region
        metrics = [[{ label = " ", expression = "SEARCH('{\"AWS/DynamoDB\",\"TableName\",\"Operation\"} \"TableName\"=\"${local.table_name}\" MetricName=\"SuccessfulRequestLatency\"', 'Average', 300)" }]]
        yAxis   = { left = { min = 0, label = "ms", showUnits = false } }
        legend  = { position = "right" }
      } },
      { type = "metric", width = 3, height = 6, x = 15, y = 7, properties = {
        view   = "timeSeries"
        title  = "Throttles"
        region = var.aws_region
        metrics = [
          [{ label = "Read", expression = "FILL(readThrottles,0)" }],
          ["AWS/DynamoDB", "ReadThrottleEvents", "TableName", local.table_name, { label = "Read", id = "readThrottles", visible = false, stat = "Sum" }],
          [{ label = "Write", expression = "FILL(writeThrottles,0)" }],
          ["AWS/DynamoDB", "WriteThrottleEvents", "TableName", local.table_name, { label = "Write", id = "writeThrottles", visible = false, stat = "Sum" }],
        ]
        annotations = { horizontal = [
          { label = "Read > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" },
          { label = "Write > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" },
        ] }
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      } },
      { type = "metric", width = 6, height = 6, x = 18, y = 7, properties = {
        view   = "timeSeries"
        title  = "Errors"
        region = var.aws_region
        metrics = concat(
          [[{ label = "System Errors", expression = local.dynamodb_error_expression }]],
          [for op in local.dynamodb_error_operations : ["AWS/DynamoDB", "SystemErrors", "Operation", op, "TableName", local.table_name, { id = "systemError${op}", visible = false, stat = "Sum" }]],
        )
        annotations = { horizontal = [{ label = "System Errors > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }] }
        yAxis       = { left = { min = 0, label = "Count", showUnits = false } }
      } },
    ]
  })
}

# Induction dashboard: the container's COA/Ontology metrics through SEARCH() (NamespaceId is
# unbounded), and the AWS/Bedrock metrics of the three invokers.
locals {
  # A SEARCH across every NamespaceId for one metric; durations are shown in minutes.
  search = {
    raw = "SEARCH('{COA/Ontology,NamespaceId} MetricName=\"%s\"', '%s', 300)"
    min = "SEARCH('{COA/Ontology,NamespaceId} MetricName=\"%s\"', '%s', 300)/60000"
  }

  # The models the per-model widgets chart: induction (Sonnet-priced), chat (Haiku-priced), the
  # grounding model only when it differs from the chat model (or its series would count twice),
  # and the embedding model.
  bedrock_models = concat(
    [var.bedrock_induction_llm_model_id, var.bedrock_chat_model_id],
    local.grounding_distinct ? [local.grounding_model_id] : [],
    [var.bedrock_embed_model_id],
  )

  # On-demand list prices (USD per 1M tokens) from the AWS Price List, kept by hand in step with
  # infra/lib/utils/bedrock-prices.ts (pinned by infra/test/utils/bedrock-prices.test.ts). Claude is
  # priced at the usage type its profile prefix bills at: Standard for geographic profiles and bare
  # ids, Standard, Global for `global.` profiles. Cohere Embed v4 has a single rate.
  bedrock_prices = {
    sonnet = { standard = { input = 2.2, output = 11.0 }, global = { input = 2.0, output = 10.0 } }
    haiku  = { standard = { input = 1.1, output = 5.5 }, global = { input = 1.0, output = 5.0 } }
    embed  = 0.12
  }
  sonnet_price    = startswith(lower(var.bedrock_induction_llm_model_id), "global.") ? local.bedrock_prices.sonnet.global : local.bedrock_prices.sonnet.standard
  haiku_price     = startswith(lower(var.bedrock_chat_model_id), "global.") ? local.bedrock_prices.haiku.global : local.bedrock_prices.haiku.standard
  grounding_price = startswith(lower(local.grounding_model_id), "global.") ? local.bedrock_prices.haiku.global : local.bedrock_prices.haiku.standard
  cost_terms = concat(
    ["si*${local.sonnet_price.input}/1000000 + so*${local.sonnet_price.output}/1000000", "hi*${local.haiku_price.input}/1000000 + ho*${local.haiku_price.output}/1000000"],
    local.grounding_distinct ? ["gi*${local.grounding_price.input}/1000000 + go*${local.grounding_price.output}/1000000"] : [],
    ["ei*${local.bedrock_prices.embed}/1000000"],
  )
  cost_metrics = concat(
    [
      { id = "si", metric = "InputTokenCount", model = var.bedrock_induction_llm_model_id },
      { id = "so", metric = "OutputTokenCount", model = var.bedrock_induction_llm_model_id },
      { id = "hi", metric = "InputTokenCount", model = var.bedrock_chat_model_id },
      { id = "ho", metric = "OutputTokenCount", model = var.bedrock_chat_model_id },
    ],
    local.grounding_distinct ? [
      { id = "gi", metric = "InputTokenCount", model = local.grounding_model_id },
      { id = "go", metric = "OutputTokenCount", model = local.grounding_model_id },
    ] : [],
    [{ id = "ei", metric = "InputTokenCount", model = var.bedrock_embed_model_id }],
  )

  stage_durations = [["FetchMetadataDurationMs", "FetchMetadata"], ["GroundingLoadDurationMs", "GroundingLoad"], ["InduceDurationMs", "Induce"], ["StoreDurationMs", "Store"]]
}

resource "aws_cloudwatch_dashboard" "induction" {
  dashboard_name = "${local.name_prefix}-ontology-induction"
  dashboard_body = jsonencode({
    start = "-P1D"
    widgets = [
      { type = "text", width = 24, height = 3, x = 0, y = 0, properties = { markdown = join("\n", [
        "# Ontology Induction — Performance, Load & Cost",
        "",
        "Metrics are emitted per **NamespaceId** under the `COA/Ontology` namespace via PutMetricData.",
        "Induction widgets use CloudWatch SEARCH() so ephemeral load-test namespaces appear automatically.",
        "Duration widgets show p50/p90 across jobs (single-value-per-job datums).",
      ]) } },
      { type = "metric", width = 12, height = 6, x = 0, y = 3, properties = {
        view   = "timeSeries"
        title  = "Stage durations (Average, min)"
        region = var.aws_region
        metrics = [for m in concat(local.stage_durations, [["InductionJobDurationMs", "JobWallclock"]]) :
          [{ label = m[1], expression = format(local.search.min, m[0], "Average"), region = var.aws_region }]
        ]
        yAxis = { left = { label = "min", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 12, y = 3, properties = {
        view   = "timeSeries"
        title  = "Stage durations (p90, min)"
        region = var.aws_region
        metrics = [for m in local.stage_durations :
          [{ label = "${m[1]} p90", expression = format(local.search.min, m[0], "p90"), region = var.aws_region }]
        ]
        yAxis = { left = { label = "min", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 0, y = 9, properties = {
        view   = "timeSeries"
        title  = "Job wallclock (p50 / p90, min)"
        region = var.aws_region
        metrics = [for m in [["InductionJobDurationMs", "p50", "JobWallclock"], ["InductionJobDurationMs", "p90", "JobWallclock"], ["InduceDurationMs", "p50", "Induce"], ["InduceDurationMs", "p90", "Induce"]] :
          [{ label = "${m[2]} ${m[1]}", expression = format(local.search.min, m[0], m[1]), region = var.aws_region }]
        ]
        yAxis = { left = { label = "min", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 12, y = 9, properties = {
        view   = "timeSeries"
        title  = "Throughput / volume (Sum)"
        region = var.aws_region
        metrics = [for m in [["TablesProcessed", "Tables"], ["ColumnsProcessed", "Columns"], ["GroundedClassesMatched", "Grounded"], ["NovelClassesCreated", "Novel"]] :
          [{ label = m[1], expression = format(local.search.raw, m[0], "Sum"), region = var.aws_region }]
        ]
        yAxis = { left = { label = "count", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 0, y = 15, properties = {
        view   = "timeSeries"
        title  = "Grounding quality"
        region = var.aws_region
        metrics = [
          [{ label = "Grounded", expression = format(local.search.raw, "GroundedClassesMatched", "Sum"), region = var.aws_region }],
          [{ label = "Novel", expression = format(local.search.raw, "NovelClassesCreated", "Sum"), region = var.aws_region }],
          [{ label = "Novel rate", expression = "novel / (grounded + novel)", yAxis = "right" }],
          [{ label = "grounded", expression = "SUM(${format(local.search.raw, "GroundedClassesMatched", "Sum")})", region = var.aws_region, visible = false, id = "grounded" }],
          [{ label = "novel", expression = "SUM(${format(local.search.raw, "NovelClassesCreated", "Sum")})", region = var.aws_region, visible = false, id = "novel" }],
        ]
        yAxis = { left = { label = "count", showUnits = false }, right = { label = "rate", min = 0, max = 1, showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 12, y = 15, properties = {
        view   = "timeSeries"
        title  = "Bedrock rerank"
        region = var.aws_region
        metrics = [
          [{ label = "Invocations", expression = format(local.search.raw, "RerankInvocations", "Sum"), region = var.aws_region }],
          [{ label = "Latency avg (ms)", expression = format(local.search.raw, "RerankLatencyMs", "Average"), region = var.aws_region, yAxis = "right" }],
          [{ label = "Latency max (ms)", expression = format(local.search.raw, "RerankLatencyMs", "Maximum"), region = var.aws_region, yAxis = "right" }],
        ]
        yAxis = { left = { label = "count", showUnits = false }, right = { label = "ms", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 0, y = 21, properties = {
        view   = "timeSeries"
        title  = "Bedrock cost (USD)"
        region = var.aws_region
        metrics = concat(
          [[{ label = "Job cost (Sum)", expression = format(local.search.raw, "InductionJobCostUsd", "Sum"), region = var.aws_region }]],
          [for t in ["BedrockInputTokens", "BedrockOutputTokens"] :
            [{ label = "${t} by Stage", expression = "SEARCH('{COA/Ontology,NamespaceId,Stage} MetricName=\"${t}\"', 'Sum', 300)", region = var.aws_region, yAxis = "right" }]
          ],
        )
        yAxis = { left = { label = "USD", showUnits = false }, right = { label = "tokens", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 12, y = 21, properties = {
        view   = "timeSeries"
        title  = "AWS/Bedrock per-model"
        region = var.aws_region
        metrics = concat(
          [for m in local.bedrock_models : ["AWS/Bedrock", "Invocations", "ModelId", m, { label = "${m} Invocations", region = var.aws_region, stat = "Sum" }]],
          [for m in local.bedrock_models : ["AWS/Bedrock", "InvocationThrottles", "ModelId", m, { label = "${m} InvocationThrottles", region = var.aws_region, stat = "Sum", yAxis = "right" }]],
        )
        yAxis = { left = { label = "invocations", showUnits = false }, right = { label = "throttles", showUnits = false } }
      } },
      { type = "metric", width = 12, height = 6, x = 0, y = 27, properties = {
        view   = "singleValue"
        title  = "Estimated run cost from AWS/Bedrock tokens (USD, Sonnet 5 / Haiku 4.5 rates)"
        region = var.aws_region
        metrics = concat(
          [[{ label = "Est. cost (USD)", expression = join(" + ", local.cost_terms) }]],
          [for c in local.cost_metrics : ["AWS/Bedrock", c.metric, "ModelId", c.model, { label = "${c.model} ${c.metric}", id = c.id, visible = false, region = var.aws_region, stat = "Sum" }]],
        )
        setPeriodToTimeRange = true
      } },
      { type = "metric", width = 12, height = 6, x = 12, y = 27, properties = {
        view   = "timeSeries"
        title  = "ECS service utilization (%)"
        region = var.aws_region
        metrics = [
          concat(["AWS/ECS", "CPUUtilization"], local.ecs_dimensions, [{ label = "CPU" }]),
          concat(["AWS/ECS", "MemoryUtilization"], local.ecs_dimensions, [{ label = "Memory" }]),
        ]
        yAxis = { left = { label = "%", min = 0, max = 100, showUnits = false } }
      } },
      { type = "metric", width = 24, height = 6, x = 0, y = 33, properties = {
        view   = "singleValue"
        title  = "Errors & throttles (Sum)"
        region = var.aws_region
        metrics = concat(
          [[{ label = "Job errors", expression = format(local.search.raw, "InductionJobErrors", "Sum"), region = var.aws_region }]],
          [for m in local.bedrock_models : ["AWS/Bedrock", "InvocationThrottles", "ModelId", m, { label = "${m} InvocationThrottles", region = var.aws_region, stat = "Sum" }]],
        )
      } },
    ]
  })
}

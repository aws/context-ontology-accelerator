# Monitoring: the SclMonitoring facade (infra/lib/constructs/monitoring.ts over
# cdk-monitoring-constructs: monitorLambda for the three functions, monitorQueueWithDlq,
# monitorTable), the grant-read metric filters and alarm, and the report-mode alarms. alarmAction is
# undefined in infra/bin/app.ts, so no alarm has an action. The dashboard has no tags
# (aws_cloudwatch_dashboard takes none).

locals {
  metric_namespace = "COA/MetricService"

  # The facade's order: the functions, the queue with its DLQ, the table.
  monitored_functions = [for k in ["MetricApiFn", "ImportWorkerFn", "ImportDlqRecoveryFn"] : aws_lambda_function.fn[k].function_name]
  function_alarm_kinds = {
    Fault     = { metric = "Errors", label = "Faults" }
    Throttled = { metric = "Throttles", label = "Throttles" }
  }
  # Keyed by function name and kind; the facade names its alarms <stack>-<resource>-<kind>-Count-Warning.
  function_alarms = { for p in setproduct(local.monitored_functions, keys(local.function_alarm_kinds)) : "${p[0]}/${p[1]}" => {
    function_name = p[0]
    kind          = p[1]
  } }

  table_name                = aws_dynamodb_table.import_jobs.name
  dynamodb_error_operations = ["GetItem", "BatchGetItem", "Scan", "Query", "GetRecords", "PutItem", "DeleteItem", "UpdateItem", "BatchWriteItem"]
  dynamodb_error_expression = join("+", [for op in local.dynamodb_error_operations : "systemError${op}"])
}

# Function alarms: faults and throttles above 1 for 3 of 3 five-minute periods.
resource "aws_cloudwatch_metric_alarm" "function" {
  for_each            = local.function_alarms
  alarm_name          = "${local.stack_name}-${each.value.function_name}-${each.value.kind}-Count-Warning"
  alarm_description   = "${each.value.kind} count is too high."
  actions_enabled     = true
  threshold           = 1
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "m1"
    label       = local.function_alarm_kinds[each.value.kind].label
    return_data = true
    metric {
      namespace   = "AWS/Lambda"
      metric_name = local.function_alarm_kinds[each.value.kind].metric
      dimensions  = { FunctionName = each.value.function_name }
      period      = 300
      stat        = "Sum"
    }
  }
}

# DLQ alarm: visible messages above 1 for 3 of 3 periods.
resource "aws_cloudwatch_metric_alarm" "dlq" {
  alarm_name          = "${local.stack_name}-${aws_sqs_queue.import_dlq.name}-DLQ-Queue-Message-Count-Max-Warning"
  alarm_description   = "Number of messages in the queue is too high."
  actions_enabled     = true
  threshold           = 1
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "missing"

  metric_query {
    id          = "m1"
    label       = "Visible"
    return_data = true
    metric {
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesVisible"
      dimensions  = { QueueName = aws_sqs_queue.import_dlq.name }
      period      = 300
      stat        = "Maximum"
    }
  }
}

# Table alarms: read and write throttles and system errors above 1 for 3 of 3 periods.
resource "aws_cloudwatch_metric_alarm" "table_throttles" {
  for_each = {
    Read  = { id = "readThrottles", metric = "ReadThrottleEvents" }
    Write = { id = "writeThrottles", metric = "WriteThrottleEvents" }
  }

  alarm_name          = "${local.stack_name}-${local.table_name}-${each.key}-Throttled-Events-Warning"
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
  alarm_name          = "${local.stack_name}-${local.table_name}-SystemError-Count-Warning"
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

# A failed grant read answers 503 in every mode, which the API's 5xx metrics do not explain: both
# transports log the event, and both filters count it in one dimensionless metric. unit "None": the
# aws provider always sends a unit, and CloudWatch treats None as none, which the CDK leaves unset.
resource "aws_cloudwatch_log_metric_filter" "grant_read_failed" {
  for_each = {
    MetricApiFn    = "MetricGrantReadFailedFilter"
    ImportWorkerFn = "ImportWorkerMetricGrantReadFailedFilter"
  }
  name           = "${local.stack_name}-${each.value}"
  log_group_name = aws_cloudwatch_log_group.fn[each.key].name
  pattern        = "{ $.event = \"metric_grant_read_failed\" }"

  metric_transformation {
    namespace = local.metric_namespace
    name      = "MetricGrantReadFailed"
    value     = "1"
    unit      = "None"
  }
}

# The stack's own alarms on the COA/MetricService metrics: Sum over 5 minutes, at least 1, missing
# data not breaching. Report mode is meant to end, so while it is on, any request it serves and any
# metric it would have hidden alarm.
locals {
  metric_alarms = merge(
    {
      grant_read_failed = {
        name        = "metric-service-grant-read-failed"
        metric      = "MetricGrantReadFailed"
        description = "The metric API or import worker could not read a caller's allowedMetrics grant (ResourceRoleMappings). A failed grant read answers 503 in every mode; report mode relaxes only enforcement of a grant that was read. Counts metric_grant_read_failed in the MetricApiFn and ImportWorkerFn logs. serve logs the same event and emits this metric as an EMF line on its AgentCore runtime log; that reaches this alarm only if CloudWatch extracts EMF from that log group, which is not shown, so also search serve's runtime log: it counts a failed grant read in three places, logged as metric_grant_read_failed (the grant could not be read), as namespace_authz_resolve_failed (the grant lookup failed), and in _resolve_unscoped_profile (no namespace gate ran; the error is raised to its caller). The MCP server also emits this metric as an EMF line when it refuses a caller whose grant it could not read, logged as grant_resolution_failed, with the same caveat."
      }
    },
    var.metric_grant_mode != "report" ? {} : { for m, what in {
      MetricGrantReportMode = "served a request in report mode"
      MetricGrantWouldHide  = "served a metric strict mode would hide"
      } : m => {
      name        = "metric-service-${lower(replace(m, "/([a-z])([A-Z])/", "$1-$2"))}"
      metric      = m
      description = "The metric API ${what} (report mode, until ${var.metric_grant_report_until}). Switch metricGrantMode to strict, or end report mode by the date it names."
    } },
  )
}

resource "aws_cloudwatch_metric_alarm" "metric" {
  for_each            = local.metric_alarms
  alarm_name          = "${local.name_prefix}-${each.value.name}"
  alarm_description   = each.value.description
  namespace           = local.metric_namespace
  metric_name         = each.value.metric
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# The facade's dashboard: per resource a header row and its graphs, positioned as the CDK lays
# them out (rows stacked top to bottom).

locals {
  # One function's rows (height 16); the CDK's Ref of a function is its name.
  dashboard_function_rows = { for name in local.monitored_functions : name => [
    { type = "text", width = 24, height = 1, x = 0, y = 0, properties = {
      markdown = "### Lambda Function **[${name}](https://${var.aws_region}.console.aws.amazon.com/lambda/home?region=${var.aws_region}#/functions/${name})**"
    } },
    { type = "metric", width = 6, height = 5, x = 0, y = 1, properties = {
      view   = "timeSeries"
      title  = "TPS"
      region = var.aws_region
      metrics = [
        [{ label = "TPS", expression = "FILL(requests,0) / PERIOD(requests)" }],
        ["AWS/Lambda", "Invocations", "FunctionName", name, { label = "Invocations", id = "requests", visible = false, stat = "Sum" }],
      ]
      yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
    } },
    { type = "metric", width = 6, height = 5, x = 6, y = 1, properties = {
      view    = "timeSeries"
      title   = "Latency"
      region  = var.aws_region
      metrics = [for p in ["P50", "P90", "P99"] : ["AWS/Lambda", "Duration", "FunctionName", name, { label = "${p} (avg: $${AVG})", stat = lower(p) }]]
      yAxis   = { left = { min = 0, label = "ms", showUnits = false } }
    } },
    { type = "metric", width = 6, height = 5, x = 12, y = 1, properties = {
      view    = "timeSeries"
      title   = "Errors (rate)"
      region  = var.aws_region
      metrics = [["AWS/Lambda", "Errors", "FunctionName", name, { label = "Faults (avg)" }]]
      yAxis   = { left = { min = 0, label = "Rate", showUnits = false } }
    } },
    { type = "metric", width = 6, height = 5, x = 18, y = 1, properties = {
      view   = "timeSeries"
      title  = "Rates"
      region = var.aws_region
      metrics = [
        ["AWS/Lambda", "Throttles", "FunctionName", name, { label = "Throttles (avg)" }],
        ["AWS/Lambda", "ProvisionedConcurrencySpilloverInvocations", "FunctionName", name, { label = "Provisioned Concurrency Spillovers (avg)" }],
      ]
      yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
    } },
    { type = "metric", width = 8, height = 5, x = 0, y = 6, properties = {
      view   = "timeSeries"
      title  = "Invocations"
      region = var.aws_region
      metrics = [
        ["AWS/Lambda", "Invocations", "FunctionName", name, { label = "Invocations", stat = "Sum" }],
        ["AWS/Lambda", "Throttles", "FunctionName", name, { label = "Throttles", stat = "Sum" }],
        ["AWS/Lambda", "ConcurrentExecutions", "FunctionName", name, { label = "Concurrent", stat = "Maximum" }],
        ["AWS/Lambda", "ProvisionedConcurrencySpilloverInvocations", "FunctionName", name, { label = "Provisioned Concurrency Spillovers", stat = "Sum" }],
      ]
      annotations = { horizontal = [{ label = "Throttles > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }] }
      yAxis       = { left = { min = 0, label = "Count", showUnits = false } }
    } },
    { type = "metric", width = 8, height = 5, x = 8, y = 6, properties = {
      view        = "timeSeries"
      title       = "Errors"
      region      = var.aws_region
      metrics     = [["AWS/Lambda", "Errors", "FunctionName", name, { label = "Faults", stat = "Sum" }]]
      annotations = { horizontal = [{ label = "Faults > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }] }
      yAxis       = { left = { min = 0, label = "Count", showUnits = false } }
    } },
    { type = "metric", width = 8, height = 5, x = 16, y = 11, properties = {
      view    = "timeSeries"
      title   = "Iterator"
      region  = var.aws_region
      metrics = [["AWS/Lambda", "IteratorAge", "FunctionName", name, { label = "Iterator Age", stat = "Maximum" }]]
      yAxis   = { left = { min = 0, label = "ms", showUnits = false } }
    } },
  ] }

  # The queue's rows (height 11) and its DLQ's (height 6); the CDK's Ref of a queue is its URL.
  queue      = { name = aws_sqs_queue.import.name, ref = aws_sqs_queue.import.url }
  dlq        = { name = aws_sqs_queue.import_dlq.name, ref = aws_sqs_queue.import_dlq.url }
  queue_link = "https://${var.aws_region}.console.aws.amazon.com/sqs/v3/home?region=${var.aws_region}#/queues/"
  dashboard_queue_rows = [
    { type = "text", width = 24, height = 1, x = 0, y = 0, properties = { markdown = "### SQS Queue **[${local.queue.name}](${local.queue_link}${local.queue.ref})**" } },
    { type = "metric", width = 8, height = 5, x = 0, y = 1, properties = {
      view   = "timeSeries"
      title  = "Message Count"
      region = var.aws_region
      metrics = [
        ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", local.queue.name, { label = "Visible", stat = "Maximum" }],
        ["AWS/SQS", "NumberOfMessagesSent", "QueueName", local.queue.name, { label = "Incoming", stat = "Sum" }],
      ]
      yAxis = { left = { min = 0, label = "Count", showUnits = false } }
    } },
    { type = "metric", width = 8, height = 5, x = 8, y = 1, properties = {
      view    = "timeSeries"
      title   = "Oldest Message Age"
      region  = var.aws_region
      metrics = [["AWS/SQS", "ApproximateAgeOfOldestMessage", "QueueName", local.queue.name, { label = "Age", stat = "Maximum" }]]
      yAxis   = { left = { min = 0, label = "sec", showUnits = false } }
    } },
    { type = "metric", width = 8, height = 5, x = 16, y = 1, properties = {
      view    = "timeSeries"
      title   = "Message Size"
      region  = var.aws_region
      metrics = [["AWS/SQS", "SentMessageSize", "QueueName", local.queue.name, { label = "Size" }]]
      yAxis   = { left = { min = 0, label = "bytes", showUnits = false } }
    } },
    { type = "metric", width = 12, height = 5, x = 0, y = 6, properties = {
      view   = "timeSeries"
      title  = "Producer vs Consumer (rate)"
      region = var.aws_region
      metrics = [
        [{ label = "Production TPS (avg: $${AVG}, max: $${MAX})", expression = "(productionVolume / PERIOD(productionVolume))" }],
        ["AWS/SQS", "NumberOfMessagesSent", "QueueName", local.queue.name, { label = "Incoming", id = "productionVolume", visible = false, stat = "Sum" }],
        [{ label = "Consumption TPS (avg: $${AVG}, max: $${MAX})", expression = "(consumptionVolume / PERIOD(consumptionVolume))" }],
        ["AWS/SQS", "NumberOfMessagesDeleted", "QueueName", local.queue.name, { label = "Deleted", id = "consumptionVolume", visible = false, stat = "Sum" }],
      ]
      yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
    } },
    { type = "metric", width = 12, height = 5, x = 12, y = 6, properties = {
      view   = "timeSeries"
      title  = "Time to drain"
      region = var.aws_region
      metrics = [
        [{ label = "Time to Drain (seconds) (avg: $${AVG}, max: $${MAX})", expression = "(visibleMessages / (consumptionVolume - incomingVolume)) * (PERIOD(consumptionVolume))" }],
        ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", local.queue.name, { label = "Visible", id = "visibleMessages", visible = false, stat = "Maximum" }],
        ["AWS/SQS", "NumberOfMessagesSent", "QueueName", local.queue.name, { label = "Incoming", id = "incomingVolume", visible = false, stat = "Sum" }],
        ["AWS/SQS", "NumberOfMessagesDeleted", "QueueName", local.queue.name, { label = "Deleted", id = "consumptionVolume", visible = false, stat = "Sum" }],
      ]
      yAxis = { left = { min = 0, label = "sec", showUnits = false } }
    } },
  ]
  dashboard_dlq_rows = [
    { type = "text", width = 24, height = 1, x = 0, y = 0, properties = { markdown = "### SQS Dead-Letter Queue **[${local.dlq.name}](${local.queue_link}${local.dlq.ref})**" } },
    { type = "metric", width = 12, height = 5, x = 0, y = 1, properties = {
      view   = "timeSeries"
      title  = "DLQ: Message Count"
      region = var.aws_region
      metrics = [
        ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", local.dlq.name, { label = "Visible", stat = "Maximum" }],
        ["AWS/SQS", "NumberOfMessagesSent", "QueueName", local.dlq.name, { label = "Incoming", stat = "Sum" }],
      ]
      annotations = { horizontal = [{ label = "Visible > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }] }
      yAxis       = { left = { min = 0, label = "Count", showUnits = false } }
    } },
    { type = "metric", width = 12, height = 5, x = 12, y = 1, properties = {
      view    = "timeSeries"
      title   = "DLQ: Oldest Message Age"
      region  = var.aws_region
      metrics = [["AWS/SQS", "ApproximateAgeOfOldestMessage", "QueueName", local.dlq.name, { label = "Age", stat = "Maximum" }]]
      yAxis   = { left = { min = 0, label = "sec", showUnits = false } }
    } },
  ]

  # The table's rows (height 7); the CDK's Ref of a table is its name.
  dashboard_table_rows = [
    { type = "text", width = 24, height = 1, x = 0, y = 0, properties = {
      markdown = "### Dynamo Table **[${local.table_name}](https://${var.aws_region}.console.aws.amazon.com/dynamodb/home?region=${var.aws_region}#tables:selected=${local.table_name})**"
    } },
    { type = "metric", width = 6, height = 3, x = 0, y = 1, properties = {
      view   = "timeSeries"
      title  = "Read Usage"
      region = var.aws_region
      metrics = [
        [{ label = "Consumed", expression = "consumed_rcu_sum/PERIOD(consumed_rcu_sum)" }],
        ["AWS/DynamoDB", "ConsumedReadCapacityUnits", "TableName", local.table_name, { id = "consumed_rcu_sum", visible = false, stat = "Sum" }],
      ]
      yAxis = { left = { min = 0, label = "Count", showUnits = false } }
    } },
    { type = "metric", width = 6, height = 3, x = 0, y = 4, properties = {
      view   = "timeSeries"
      title  = "Write Usage"
      region = var.aws_region
      metrics = [
        [{ label = "Consumed", expression = "consumed_wcu_sum/PERIOD(consumed_wcu_sum)" }],
        ["AWS/DynamoDB", "ConsumedWriteCapacityUnits", "TableName", local.table_name, { id = "consumed_wcu_sum", visible = false, stat = "Sum" }],
      ]
      yAxis = { left = { min = 0, label = "Count", showUnits = false } }
    } },
    { type = "metric", width = 9, height = 6, x = 6, y = 1, properties = {
      view    = "timeSeries"
      title   = "Latency (Average)"
      region  = var.aws_region
      metrics = [[{ label = " ", expression = "SEARCH('{\"AWS/DynamoDB\",\"TableName\",\"Operation\"} \"TableName\"=\"${local.table_name}\" MetricName=\"SuccessfulRequestLatency\"', 'Average', 300)" }]]
      yAxis   = { left = { min = 0, label = "ms", showUnits = false } }
      legend  = { position = "right" }
    } },
    { type = "metric", width = 3, height = 6, x = 15, y = 1, properties = {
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
    { type = "metric", width = 6, height = 6, x = 18, y = 1, properties = {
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

  dashboard_segments = concat(
    [for name in local.monitored_functions : { height = 16, widgets = local.dashboard_function_rows[name] }],
    [
      { height = 11, widgets = local.dashboard_queue_rows },
      { height = 6, widgets = local.dashboard_dlq_rows },
      { height = 7, widgets = local.dashboard_table_rows },
    ],
  )
  dashboard_offsets = [for i in range(length(local.dashboard_segments)) : sum(concat([0], [for s in slice(local.dashboard_segments, 0, i) : s.height]))]
}

resource "aws_cloudwatch_dashboard" "monitoring" {
  dashboard_name = local.stack_name
  dashboard_body = jsonencode({
    start          = "-PT8H"
    periodOverride = "inherit"
    widgets        = flatten([for i, s in local.dashboard_segments : [for w in s.widgets : merge(w, { y = w.y + local.dashboard_offsets[i] })]])
  })
}

# Monitoring: the Databricks parameter-write detection (audit log group, EventBridge rules, metric
# filter, alarm), the document stop/cleanup alarms, the SclMonitoring facade's alarms and dashboard
# (infra/lib/constructs/monitoring.ts over cdk-monitoring-constructs), and the structured scan
# dashboard. alarmAction is undefined in infra/bin/app.ts, so no alarm has an action. The
# dashboards have no tags (aws_cloudwatch_dashboard takes none).

locals {
  # The CloudWatch namespace of this service's custom metrics.
  sources_metric_namespace = "COA/Sources"
}

# Databricks parameter-write detection. Every write under the Databricks per-source config path,
# from CloudTrail through EventBridge, is recorded in a log group; a write by a principal other
# than the sources API role or the CDK execution role raises UnexpectedConnectorParameterWrite.
# It needs a CloudTrail trail logging management events in the account and region, which this
# stack does not create.

resource "aws_cloudwatch_log_group" "databricks_parameter_audit" {
  name              = "/aws/events/${local.name_prefix}-databricks-parameter-writes"
  retention_in_days = 365
  skip_destroy      = local.is_prod
}

locals {
  databricks_sources_prefix = "${local.ssm_prefix}/${var.env}/connectors/databricks/sources/"
  # PutParameter / DeleteParameter name one parameter; DeleteParameters names a list.
  databricks_parameter_rules = {
    writes        = { event_names = ["PutParameter", "DeleteParameter"], field = "name", construct = "DatabricksParameterWriteRule" }
    batch-deletes = { event_names = ["DeleteParameters"], field = "names", construct = "DatabricksParameterBatchDeleteRule" }
  }

  # The CDK's unique id of a construct directly under the stack (makeUniqueId): the path's
  # alphanumerics plus the first 8 hex digits, upper case, of its MD5.
  stack_id = replace(local.stack_name, "/[^A-Za-z0-9]/", "")
  log_policy_construct = { for k, r in local.databricks_parameter_rules : k =>
    "EventsLogGroupPolicy${local.stack_id}${r.construct}${upper(substr(md5("${local.stack_name}/${r.construct}"), 0, 8))}"
  }
}

resource "aws_cloudwatch_event_rule" "databricks_parameter" {
  for_each    = local.databricks_parameter_rules
  name        = "${local.name_prefix}-databricks-parameter-${each.key}"
  description = "Records every write under the Databricks per-source config path for UnexpectedConnectorParameterWrite. Requires a CloudTrail trail logging management events in this account and region; this stack creates none."
  event_pattern = jsonencode({
    source        = ["aws.ssm"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventSource       = ["ssm.amazonaws.com"]
      eventName         = each.value.event_names
      requestParameters = { (each.value.field) = [{ prefix = local.databricks_sources_prefix }] }
    }
  })
}

resource "aws_cloudwatch_event_target" "databricks_parameter" {
  for_each  = aws_cloudwatch_event_rule.databricks_parameter
  rule      = each.value.name
  target_id = "Target0"
  arn       = aws_cloudwatch_log_group.databricks_parameter_audit.arn
}

# targets.CloudWatchLogGroup's resource policy letting EventBridge write the group. The CDK puts it
# with an AwsCustomResource (Custom::CloudwatchLogResourcePolicy, its provider function and role),
# one per rule with the same document; the native resource replaces both.
resource "aws_cloudwatch_log_resource_policy" "databricks_parameter" {
  for_each = local.databricks_parameter_rules
  # The name the CDK's custom resource puts the policy under.
  policy_name = "${local.stack_id}${local.log_policy_construct[each.key]}${upper(substr(md5("${local.stack_name}/${local.log_policy_construct[each.key]}"), 0, 8))}"
  policy_document = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = ["logs:PutLogEvents", "logs:CreateLogStream"]
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Resource  = "${aws_cloudwatch_log_group.databricks_parameter_audit.arn}:*"
    }]
  })
}

locals {
  # The default CDK bootstrap execution role, as the CDK builds it from the stack's account and region.
  cfn_exec_role_name = var.cdk_cfn_exec_role_name != "" ? var.cdk_cfn_exec_role_name : "cdk-hnb659fds-cfn-exec-role-${local.account_id}-${var.aws_region}"
  issuer_field       = "$.detail.userIdentity.sessionContext.sessionIssuer.userName"
}

# NOT EXISTS first: a principal with no sessionContext (an IAM user, a root call) is not covered by
# the != terms, as a comparison against an absent field is false.
resource "aws_cloudwatch_log_metric_filter" "databricks_unexpected_parameter_write" {
  name           = "${local.stack_name}-DatabricksUnexpectedParameterWriteFilter"
  log_group_name = aws_cloudwatch_log_group.databricks_parameter_audit.name
  pattern        = "{ (${local.issuer_field} NOT EXISTS) || ((${local.issuer_field} != \"${aws_iam_role.sources_api.name}\") && (${local.issuer_field} != \"${local.cfn_exec_role_name}\")) }"

  metric_transformation {
    namespace = local.sources_metric_namespace
    name      = "UnexpectedConnectorParameterWrite"
    value     = "1"
  }
}

# Run-fenced writes the KG build task rejected, by writer (the sources API and run cleanup emit
# the metric themselves).
resource "aws_cloudwatch_log_metric_filter" "doc_kg_build_fenced_write_rejected" {
  name           = "${local.stack_name}-DocKgBuildFencedWriteRejectedFilter"
  log_group_name = aws_cloudwatch_log_group.kg_build.name
  pattern        = "{ $.event = \"fenced_write_rejected\" }"

  metric_transformation {
    namespace  = local.sources_metric_namespace
    name       = "FencedWriteRejected"
    value      = "1"
    dimensions = { Writer = "$.writer" }
  }
}

# The ingestion trigger could not check the executions holding its admission slots. A waiting
# message retries every minute, so the alarm wants 15 minutes of failures.
resource "aws_cloudwatch_log_metric_filter" "doc_ingestion_slot_reconciliation_failed" {
  name           = "${local.stack_name}-DocIngestionSlotReconciliationFailedFilter"
  log_group_name = aws_cloudwatch_log_group.doc_ingestion_trigger.name
  pattern        = "{ $.event = \"ingestion_slot_reconciliation_failed\" }"

  metric_transformation {
    namespace = local.sources_metric_namespace
    name      = "DocIngestionSlotReconciliationFailed"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "doc_ingestion_slot_reconciliation_failed" {
  alarm_name          = "${local.name_prefix}-doc-ingestion-slot-reconciliation-failed"
  alarm_description   = "The document-ingestion trigger could not check whether the executions holding its admission slots are still running (DescribeExecution failed), so waiting ingestions may never start. Search the sources-doc-ingestion-trigger logs for ingestion_slot_reconciliation_failed for the error code, and check the semaphore item (PK SYSTEM#DOC_INGESTION) against the running executions."
  namespace           = local.sources_metric_namespace
  metric_name         = "DocIngestionSlotReconciliationFailed"
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
}

# A terminal scan or ingestion event the reaper did not handle (the reaper failures queue).
resource "aws_cloudwatch_metric_alarm" "reaper_failures" {
  alarm_name          = "${local.name_prefix}-sources-reaper-failures"
  alarm_description   = "A scan or ingestion terminal event was not handled by the reaper: the reaper failed after Lambda's retries, or EventBridge could not invoke it. The source may still read SCANNING or ENRICHING, and a document ingestion's admission slot may still be held. A message from Lambda carries the original event in requestPayload; a message from EventBridge is the event itself, with ERROR_CODE and ERROR_MESSAGE as message attributes. Invoke the reaper with the event, or check the source and the semaphore item (PK SYSTEM#DOC_INGESTION) by hand. Delete each message once handled: the alarm stays in ALARM while any message remains."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.reaper_failures.name }
  statistic           = "Maximum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# The stack's own alarms on the COA/Sources metrics: Sum over 5 minutes, at least 1, missing data
# not breaching.
locals {
  sources_alarms = {
    databricks_unexpected_parameter_write = {
      name        = "databricks-unexpected-parameter-write"
      metric      = "UnexpectedConnectorParameterWrite"
      description = "A principal outside the allowlist wrote or deleted a Databricks per-source config parameter. Treat as a potential cross-source credential repoint: compare the parameter's credentialSecretArn and namespaceId against the source record before dismissing. A repoint resolves SUCCESSFULLY, so no other metric can see it. NOTE: this alarm depends on a CloudTrail trail logging management events in this account and region, which this stack does not create — in an account without one it never fires and the parameter write scope on the sources-API role is the only control."
    }
    doc_run_cleanup_failed = {
      name        = "sources-run-cleanup-failed"
      metric      = "RunCleanupFailed"
      description = "A run cleanup failed. The source is STOP_FAILED, and the rows the stopped run wrote stay in the graph until a stop is retried or the source is deleted. Answers keep coming from the last committed run and do not use the stopped run's passages."
    }
    doc_stop_failed = {
      name        = "sources-stop-failed"
      metric      = "StopFailed"
      description = "A document source entered STOP_FAILED: its stopped run's data could not be removed."
    }
    doc_run_cleanup_start_failed = {
      name        = "sources-run-cleanup-start-failed"
      metric      = "RunCleanupStartFailed"
      description = "A stop was accepted but its run cleanup could not be started. The source stays STOPPING, blocking rescan and delete, until the run is stopped again (Retry stop)."
    }
    doc_stop_finalize_failed = {
      name        = "sources-stop-finalize-failed"
      metric      = "StopFinalizeFailed"
      description = "A stop was recorded but its workflow could not be stopped or the source could not be moved to STOPPING. The source stays in its scanning status, blocking rescan and delete, until the run is stopped again."
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "sources" {
  for_each            = local.sources_alarms
  alarm_name          = "${local.name_prefix}-${each.value.name}"
  alarm_description   = each.value.description
  namespace           = local.sources_metric_namespace
  metric_name         = each.value.metric
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "doc_stop_to_quiescent" {
  alarm_name          = "${local.name_prefix}-sources-stop-to-quiescent-seconds"
  alarm_description   = "p95 time from an accepted stop to verified cleanup is above 30 minutes. A stopped preprocessing task exits within its 30 s ECS stop timeout, inside the cleanup's quiescence wait; the staging step retries, for up to 31 minutes, only when a staging write lands after its delete."
  namespace           = local.sources_metric_namespace
  metric_name         = "StopToQuiescentSeconds"
  extended_statistic  = "p95"
  period              = 3600
  threshold           = 1800
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "doc_fenced_write_rejected" {
  alarm_name          = "${local.name_prefix}-sources-fenced-write-rejected"
  alarm_description   = "Run-fenced writes from the sources API, run cleanup or KG build task were rejected more than 5 times in an hour. A few are expected during a stop. The trigger and the workflow's own DynamoDB writes are not counted."
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "expr_1"
    expression  = "FILL(api, 0) + FILL(cleanup, 0) + FILL(kg, 0)"
    label       = "FencedWriteRejected"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = { api = "StopApi", cleanup = "RunCleanup", kg = "kg_build" }
    content {
      id          = metric_query.key
      return_data = false
      metric {
        namespace   = local.sources_metric_namespace
        metric_name = "FencedWriteRejected"
        dimensions  = { Writer = metric_query.value }
        period      = 3600
        stat        = "Sum"
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "doc_run_cleanup_timed_out_or_aborted" {
  alarm_name          = "${local.name_prefix}-sources-run-cleanup-timed-out-or-aborted"
  alarm_description   = "A run cleanup execution timed out or was aborted. If its source is still STOPPING, stop the run again (Retry stop)."
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "expr_1"
    expression  = "FILL(timedOut, 0) + FILL(aborted, 0)"
    label       = "RunCleanupTimedOutOrAborted"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = { timedOut = "ExecutionsTimedOut", aborted = "ExecutionsAborted" }
    content {
      id          = metric_query.key
      return_data = false
      metric {
        namespace   = "AWS/States"
        metric_name = metric_query.value
        dimensions  = { StateMachineArn = aws_sfn_state_machine.doc_run_cleanup.arn }
        period      = 300
        stat        = "Sum"
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "doc_run_cleanup_reaper_dlq" {
  alarm_name          = "${local.name_prefix}-sources-run-cleanup-reaper-dlq"
  alarm_description   = "A run cleanup failure event could not be recorded on its source, which stays STOPPING until the run is stopped again. Inspect the message, then stop the source's run again."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dlq["doc-run-cleanup-reaper"].name }
  statistic           = "Maximum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

# The SclMonitoring facade (monitorLambda, monitorStateMachine, monitorQueueWithDlq): a fault and a
# throttle alarm per function, a failure alarm per state machine, a message-count alarm per DLQ, each
# above 1 for 3 of 3 five-minute periods, and a dashboard row per resource in this order.

locals {
  monitored_functions = concat(
    [
      aws_lambda_function.sources_api,
      aws_lambda_function.db_connector,
      aws_lambda_function.bulk_review_worker,
      aws_lambda_function.db_scan_trigger,
      aws_lambda_function.doc_deletion_cleanup,
      aws_lambda_function.doc_run_cleanup,
      aws_lambda_function.doc_ingestion_trigger,
      aws_lambda_function.federation_provisioner,
      aws_lambda_function.source_delete_worker,
    ],
    # The facade adds these after the state machines.
    [aws_lambda_function.glue_event_rescan],
    [aws_lambda_function.graph_verify],
    [aws_lambda_function.doc_ingestion_dlq_recovery],
  )
  # Construct ids, which name the state machines in the alarms and the dashboard.
  monitored_state_machines = [
    { id = "DbScanStateMachine", arn = aws_sfn_state_machine.db_scan.arn },
    { id = "SourcesDocIngestionStateMachine", arn = aws_sfn_state_machine.doc_ingestion.arn },
    { id = "SourcesDocDeletionStateMachine", arn = aws_sfn_state_machine.doc_deletion.arn },
    { id = "SourcesDocRunCleanupStateMachine", arn = aws_sfn_state_machine.doc_run_cleanup.arn },
  ]
  monitored_queues = ["db-scan", "graph-verify", "bulk-review", "doc-ingestion", "glue-event", "delete"]

  function_alarm_kinds = {
    Fault     = { metric = "Errors", label = "Faults" }
    Throttled = { metric = "Throttles", label = "Throttles" }
  }
  # Keyed by function name and kind; the facade names its alarms <stack>-<resource>-<kind>-Count-Warning.
  function_alarms = { for p in setproduct(local.monitored_functions[*].function_name, keys(local.function_alarm_kinds)) : "${p[0]}/${p[1]}" => {
    function_name = p[0]
    kind          = p[1]
  } }
}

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

resource "aws_cloudwatch_metric_alarm" "state_machine" {
  for_each            = { for m in local.monitored_state_machines : m.id => m.arn }
  alarm_name          = "${local.stack_name}-${each.key}-Failure-Count-Warning"
  alarm_description   = "Failure count is too high."
  actions_enabled     = true
  threshold           = 1
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "m1"
    label       = "Failed"
    return_data = true
    metric {
      namespace   = "AWS/States"
      metric_name = "ExecutionsFailed"
      dimensions  = { StateMachineArn = each.value }
      period      = 300
      stat        = "Sum"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "dlq" {
  for_each            = toset(local.monitored_queues)
  alarm_name          = "${local.stack_name}-${aws_sqs_queue.dlq[each.key].name}-DLQ-Queue-Message-Count-Max-Warning"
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
      dimensions  = { QueueName = aws_sqs_queue.dlq[each.key].name }
      period      = 300
      stat        = "Maximum"
    }
  }
}

# The facade's dashboard: per resource a header row and its graphs, positioned as the CDK lays
# them out (rows stacked top to bottom), then the stack's own alarm widgets (showAlarm).

locals {
  # One function's rows (height 16). f.name is its name, f.ref the Ref the CDK writes (the same).
  dashboard_function_rows = { for fn in local.monitored_functions : fn.function_name => [for f in [{ name = fn.function_name, ref = fn.function_name }] : [
    {
      type   = "text"
      width  = 24
      height = 1
      x      = 0
      y      = 0
      properties = {
        markdown = "### Lambda Function **[${f.name}](https://${var.aws_region}.console.aws.amazon.com/lambda/home?region=${var.aws_region}#/functions/${f.ref})**"
      }
    },
    {
      type   = "metric"
      width  = 6
      height = 5
      x      = 0
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "TPS"
        region = var.aws_region
        metrics = [
          [{ label = "TPS", expression = "FILL(requests,0) / PERIOD(requests)" }],
          [
            "AWS/Lambda",
            "Invocations",
            "FunctionName",
            f.ref,
            { label = "Invocations", id = "requests", visible = false, stat = "Sum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 6
      height = 5
      x      = 6
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Latency"
        region = var.aws_region
        metrics = [
          [
            "AWS/Lambda",
            "Duration",
            "FunctionName",
            f.ref,
            { label = "P50 (avg: $${AVG})", stat = "p50" },
          ],
          [
            "AWS/Lambda",
            "Duration",
            "FunctionName",
            f.ref,
            { label = "P90 (avg: $${AVG})", stat = "p90" },
          ],
          [
            "AWS/Lambda",
            "Duration",
            "FunctionName",
            f.ref,
            { label = "P99 (avg: $${AVG})", stat = "p99" },
          ],
        ]
        yAxis = { left = { min = 0, label = "ms", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 6
      height = 5
      x      = 12
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Errors (rate)"
        region = var.aws_region
        metrics = [
          [
            "AWS/Lambda",
            "Errors",
            "FunctionName",
            f.ref,
            { label = "Faults (avg)" },
          ],
        ]
        yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 6
      height = 5
      x      = 18
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Rates"
        region = var.aws_region
        metrics = [
          [
            "AWS/Lambda",
            "Throttles",
            "FunctionName",
            f.ref,
            { label = "Throttles (avg)" },
          ],
          [
            "AWS/Lambda",
            "ProvisionedConcurrencySpilloverInvocations",
            "FunctionName",
            f.ref,
            { label = "Provisioned Concurrency Spillovers (avg)" },
          ],
        ]
        yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 8
      height = 5
      x      = 0
      y      = 6
      properties = {
        view   = "timeSeries"
        title  = "Invocations"
        region = var.aws_region
        metrics = [
          [
            "AWS/Lambda",
            "Invocations",
            "FunctionName",
            f.ref,
            { label = "Invocations", stat = "Sum" },
          ],
          [
            "AWS/Lambda",
            "Throttles",
            "FunctionName",
            f.ref,
            { label = "Throttles", stat = "Sum" },
          ],
          [
            "AWS/Lambda",
            "ConcurrentExecutions",
            "FunctionName",
            f.ref,
            { label = "Concurrent", stat = "Maximum" },
          ],
          [
            "AWS/Lambda",
            "ProvisionedConcurrencySpilloverInvocations",
            "FunctionName",
            f.ref,
            { label = "Provisioned Concurrency Spillovers", stat = "Sum" },
          ],
        ]
        annotations = {
          horizontal = [
            {
              label = "Throttles > 1 for 3 datapoints within 15 minutes"
              value = 1
              yAxis = "left"
            },
          ]
        }
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 8
      height = 5
      x      = 8
      y      = 6
      properties = {
        view   = "timeSeries"
        title  = "Errors"
        region = var.aws_region
        metrics = [
          [
            "AWS/Lambda",
            "Errors",
            "FunctionName",
            f.ref,
            { label = "Faults", stat = "Sum" },
          ],
        ]
        annotations = {
          horizontal = [{ label = "Faults > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }]
        }
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 8
      height = 5
      x      = 16
      y      = 11
      properties = {
        view   = "timeSeries"
        title  = "Iterator"
        region = var.aws_region
        metrics = [
          [
            "AWS/Lambda",
            "IteratorAge",
            "FunctionName",
            f.ref,
            { label = "Iterator Age", stat = "Maximum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "ms", showUnits = false } }
      }
    },
  ]][0] }

  # One state machine's rows (height 6).
  dashboard_state_machine_rows = { for sm in local.monitored_state_machines : sm.id => [for m in [{ id = sm.id, ref = sm.arn }] : [
    {
      type   = "text"
      width  = 24
      height = 1
      x      = 0
      y      = 0
      properties = {
        markdown = "### State Machine **[${m.id}](https://${var.aws_region}.console.aws.amazon.com/states/home?region=${var.aws_region}#/statemachines/view/${m.ref})**"
      }
    },
    {
      type   = "metric"
      width  = 6
      height = 5
      x      = 0
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Duration"
        region = var.aws_region
        metrics = [
          [
            "AWS/States",
            "ExecutionTime",
            "StateMachineArn",
            m.ref,
            { label = "P50", stat = "p50" },
          ],
          [
            "AWS/States",
            "ExecutionTime",
            "StateMachineArn",
            m.ref,
            { label = "P90", stat = "p90" },
          ],
          [
            "AWS/States",
            "ExecutionTime",
            "StateMachineArn",
            m.ref,
            { label = "P99", stat = "p99" },
          ],
        ]
        yAxis = { left = { min = 0, label = "ms", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 12
      height = 5
      x      = 6
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Executions"
        region = var.aws_region
        metrics = [
          [
            "AWS/States",
            "ExecutionsStarted",
            "StateMachineArn",
            m.ref,
            { color = "#0073e6", label = "Started", stat = "Sum" },
          ],
          [
            "AWS/States",
            "ExecutionsSucceeded",
            "StateMachineArn",
            m.ref,
            { color = "#2ca02c", label = "Succeeded", stat = "Sum" },
          ],
          [
            "AWS/States",
            "ExecutionsFailed",
            "StateMachineArn",
            m.ref,
            { color = "#d13212", label = "Failed", stat = "Sum" },
          ],
          [
            "AWS/States",
            "ExecutionsAborted",
            "StateMachineArn",
            m.ref,
            { color = "#ff9900", label = "Aborted", stat = "Sum" },
          ],
          [
            "AWS/States",
            "ExecutionThrottled",
            "StateMachineArn",
            m.ref,
            { color = "#5928ed", label = "Throttled", stat = "Sum" },
          ],
          [
            "AWS/States",
            "ExecutionsTimedOut",
            "StateMachineArn",
            m.ref,
            { color = "#333333", label = "Timeout", stat = "Sum" },
          ],
        ]
        annotations = {
          horizontal = [{ label = "Failed > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }]
        }
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 6
      height = 5
      x      = 18
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Errors (rate)"
        region = var.aws_region
        metrics = [
          [
            "AWS/States",
            "ExecutionsFailed",
            "StateMachineArn",
            m.ref,
            { color = "#d13212", label = "Failed (avg)" },
          ],
        ]
        yAxis = {}
      }
    },
  ]][0] }

  # One queue's rows (height 11) and its DLQ's (height 6).
  dashboard_queue_rows = { for k in local.monitored_queues : k => [for q in [{ name = aws_sqs_queue.work[k].name, ref = aws_sqs_queue.work[k].url, queue_name = aws_sqs_queue.work[k].name }] : [
    {
      type   = "text"
      width  = 24
      height = 1
      x      = 0
      y      = 0
      properties = {
        markdown = "### SQS Queue **[${q.name}](https://${var.aws_region}.console.aws.amazon.com/sqs/v3/home?region=${var.aws_region}#/queues/${q.ref})**"
      }
    },
    {
      type   = "metric"
      width  = 8
      height = 5
      x      = 0
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Message Count"
        region = var.aws_region
        metrics = [
          [
            "AWS/SQS",
            "ApproximateNumberOfMessagesVisible",
            "QueueName",
            q.queue_name,
            { label = "Visible", stat = "Maximum" },
          ],
          [
            "AWS/SQS",
            "NumberOfMessagesSent",
            "QueueName",
            q.queue_name,
            { label = "Incoming", stat = "Sum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 8
      height = 5
      x      = 8
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Oldest Message Age"
        region = var.aws_region
        metrics = [
          [
            "AWS/SQS",
            "ApproximateAgeOfOldestMessage",
            "QueueName",
            q.queue_name,
            { label = "Age", stat = "Maximum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "sec", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 8
      height = 5
      x      = 16
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "Message Size"
        region = var.aws_region
        metrics = [
          [
            "AWS/SQS",
            "SentMessageSize",
            "QueueName",
            q.queue_name,
            { label = "Size" },
          ],
        ]
        yAxis = { left = { min = 0, label = "bytes", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 12
      height = 5
      x      = 0
      y      = 6
      properties = {
        view   = "timeSeries"
        title  = "Producer vs Consumer (rate)"
        region = var.aws_region
        metrics = [
          [
            {
              label      = "Production TPS (avg: $${AVG}, max: $${MAX})"
              expression = "(productionVolume / PERIOD(productionVolume))"
            },
          ],
          [
            "AWS/SQS",
            "NumberOfMessagesSent",
            "QueueName",
            q.queue_name,
            { label = "Incoming", id = "productionVolume", visible = false, stat = "Sum" },
          ],
          [
            {
              label      = "Consumption TPS (avg: $${AVG}, max: $${MAX})"
              expression = "(consumptionVolume / PERIOD(consumptionVolume))"
            },
          ],
          [
            "AWS/SQS",
            "NumberOfMessagesDeleted",
            "QueueName",
            q.queue_name,
            { label = "Deleted", id = "consumptionVolume", visible = false, stat = "Sum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 12
      height = 5
      x      = 12
      y      = 6
      properties = {
        view   = "timeSeries"
        title  = "Time to drain"
        region = var.aws_region
        metrics = [
          [
            {
              label      = "Time to Drain (seconds) (avg: $${AVG}, max: $${MAX})"
              expression = "(visibleMessages / (consumptionVolume - incomingVolume)) * (PERIOD(consumptionVolume))"
            },
          ],
          [
            "AWS/SQS",
            "ApproximateNumberOfMessagesVisible",
            "QueueName",
            q.queue_name,
            { label = "Visible", id = "visibleMessages", visible = false, stat = "Maximum" },
          ],
          [
            "AWS/SQS",
            "NumberOfMessagesSent",
            "QueueName",
            q.queue_name,
            { label = "Incoming", id = "incomingVolume", visible = false, stat = "Sum" },
          ],
          [
            "AWS/SQS",
            "NumberOfMessagesDeleted",
            "QueueName",
            q.queue_name,
            { label = "Deleted", id = "consumptionVolume", visible = false, stat = "Sum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "sec", showUnits = false } }
      }
    },
  ]][0] }
  dashboard_dlq_rows = { for k in local.monitored_queues : k => [for d in [{ name = aws_sqs_queue.dlq[k].name, ref = aws_sqs_queue.dlq[k].url, queue_name = aws_sqs_queue.dlq[k].name }] : [
    {
      type   = "text"
      width  = 24
      height = 1
      x      = 0
      y      = 0
      properties = {
        markdown = "### SQS Dead-Letter Queue **[${d.name}](https://${var.aws_region}.console.aws.amazon.com/sqs/v3/home?region=${var.aws_region}#/queues/${d.ref})**"
      }
    },
    {
      type   = "metric"
      width  = 12
      height = 5
      x      = 0
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "DLQ: Message Count"
        region = var.aws_region
        metrics = [
          [
            "AWS/SQS",
            "ApproximateNumberOfMessagesVisible",
            "QueueName",
            d.queue_name,
            { label = "Visible", stat = "Maximum" },
          ],
          [
            "AWS/SQS",
            "NumberOfMessagesSent",
            "QueueName",
            d.queue_name,
            { label = "Incoming", stat = "Sum" },
          ],
        ]
        annotations = {
          horizontal = [{ label = "Visible > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }]
        }
        yAxis = { left = { min = 0, label = "Count", showUnits = false } }
      }
    },
    {
      type   = "metric"
      width  = 12
      height = 5
      x      = 12
      y      = 1
      properties = {
        view   = "timeSeries"
        title  = "DLQ: Oldest Message Age"
        region = var.aws_region
        metrics = [
          [
            "AWS/SQS",
            "ApproximateAgeOfOldestMessage",
            "QueueName",
            d.queue_name,
            { label = "Age", stat = "Maximum" },
          ],
        ]
        yAxis = { left = { min = 0, label = "sec", showUnits = false } }
      }
    },
  ]][0] }

  # The stack's alarms, one 6x3 widget each, stacked (height 27).
  dashboard_alarm_widgets = [for i, a in [
    { alarm = aws_cloudwatch_metric_alarm.sources["databricks_unexpected_parameter_write"].arn, title = "Databricks per-source config writes outside the allowlist (needs a CloudTrail trail)" },
    { alarm = aws_cloudwatch_metric_alarm.reaper_failures.arn, title = "Scan and ingestion terminal events the reaper did not handle" },
    { alarm = aws_cloudwatch_metric_alarm.sources["doc_run_cleanup_failed"].arn, title = "Run cleanups failed" },
    { alarm = aws_cloudwatch_metric_alarm.sources["doc_stop_failed"].arn, title = "Sources entering STOP_FAILED" },
    { alarm = aws_cloudwatch_metric_alarm.doc_stop_to_quiescent.arn, title = "Stop to verified cleanup (p95 seconds)" },
    { alarm = aws_cloudwatch_metric_alarm.doc_fenced_write_rejected.arn, title = "Fenced writes rejected (API, run cleanup, KG build)" },
    { alarm = aws_cloudwatch_metric_alarm.sources["doc_run_cleanup_start_failed"].arn, title = "Run cleanups that could not start" },
    { alarm = aws_cloudwatch_metric_alarm.sources["doc_stop_finalize_failed"].arn, title = "Stops that could not be completed" },
    { alarm = aws_cloudwatch_metric_alarm.doc_run_cleanup_timed_out_or_aborted.arn, title = "Run cleanups timed out or aborted" },
    { alarm = aws_cloudwatch_metric_alarm.doc_run_cleanup_reaper_dlq.arn, title = "Run cleanup reaper events not processed" },
    ] : { type = "alarm", width = 6, height = 3, x = 0, y = 3 * i, properties = { title = a.title, alarms = [a.alarm] } }
  ]

  # The facade's order: the first nine functions, the state machines, the remaining functions, each
  # queue with its DLQ, then the alarms.
  dashboard_segments = concat(
    [for fn in slice(local.monitored_functions, 0, 9) : { height = 16, widgets = local.dashboard_function_rows[fn.function_name] }],
    [for sm in local.monitored_state_machines : { height = 6, widgets = local.dashboard_state_machine_rows[sm.id] }],
    [for fn in slice(local.monitored_functions, 9, length(local.monitored_functions)) : { height = 16, widgets = local.dashboard_function_rows[fn.function_name] }],
    flatten([for k in local.monitored_queues : [
      { height = 11, widgets = local.dashboard_queue_rows[k] },
      { height = 6, widgets = local.dashboard_dlq_rows[k] },
    ]]),
    [{ height = 3 * length(local.dashboard_alarm_widgets), widgets = local.dashboard_alarm_widgets }],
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

# Structured scan dashboard: the scan pipeline, the enrichment model's and the vision model's Bedrock
# metrics.
locals {
  # visionPricesPer1K in sources-stack.ts: on-demand list prices in USD per 1K tokens, kept by hand;
  # a model with no entry gets no cost estimate.
  vision_price = lookup({
    "global.anthropic.claude-sonnet-5-5" = { input = 0.002, output = 0.01 }
  }, var.bedrock_vision_model_id, null)
}

resource "aws_cloudwatch_dashboard" "scan" {
  dashboard_name = "${local.stack_name}-structured-scan"
  dashboard_body = jsonencode({
    start = "-P1D"
    widgets = concat([
      {
        type   = "text"
        width  = 24
        height = 4
        x      = 0
        y      = 0
        properties = {
          markdown = "# Structured Scan & Enrichment Pipeline\n\nCustom metrics publish to `COA/Sources` from the sources **Lambdas** via EMF-stdout, dimensioned by `SourceType`.\nWidgets use CloudWatch SEARCH() so a new source subtype appears without a stack change.\nThe enrichment **ECS task** has no PutMetricData grant and a plain awsLogs driver, so it emits no custom metrics —\nLLM latency/token/error visibility below comes from the AWS/Bedrock namespace instead."
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 4
        properties = {
          view   = "timeSeries"
          title  = "Scan duration by SourceType (p50 / p90 / p99, ms)"
          region = var.aws_region
          metrics = [
            [
              {
                label      = "ScanDuration p50"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"ScanDuration\"', 'p50', 300)"
                region     = var.aws_region
              },
            ],
            [
              {
                label      = "ScanDuration p90"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"ScanDuration\"', 'p90', 300)"
                region     = var.aws_region
              },
            ],
            [
              {
                label      = "ScanDuration p99"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"ScanDuration\"', 'p99', 300)"
                region     = var.aws_region
              },
            ],
          ]
          yAxis = { left = { label = "ms", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 4
        properties = {
          view   = "timeSeries"
          title  = "Scan stage durations (Average, ms)"
          region = var.aws_region
          metrics = [
            [
              {
                label      = "Validation"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"ValidationLatency\"', 'Average', 300)"
                region     = var.aws_region
              },
            ],
            [
              {
                label      = "Discovery"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"DiscoveryDuration\"', 'Average', 300)"
                region     = var.aws_region
              },
            ],
            [
              {
                label      = "Scan wallclock"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"ScanDuration\"', 'Average', 300)"
                region     = var.aws_region
              },
            ],
          ]
          yAxis = { left = { label = "ms", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 10
        properties = {
          view   = "timeSeries"
          title  = "Tables discovered by SourceType (Sum)"
          region = var.aws_region
          metrics = [
            [
              {
                label      = "TablesDiscovered"
                expression = "SEARCH('{COA/Sources,SourceType} MetricName=\"TablesDiscovered\"', 'Sum', 300)"
                region     = var.aws_region
              },
            ],
          ]
          yAxis = { left = { label = "tables", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 10
        properties = {
          view   = "timeSeries"
          title  = "Catalog asset writes — Create / Update (Sum)"
          region = var.aws_region
          metrics = [
            [
              {
                label      = "Asset writes by Operation"
                expression = "SEARCH('{COA/Sources,Operation} MetricName=\"CatalogAssetWrites\"', 'Sum', 300)"
                region     = var.aws_region
              },
            ],
          ]
          yAxis = { left = { label = "assets", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 16
        properties = {
          view   = "timeSeries"
          title  = "Connection validation — Success / Failure (Sum)"
          region = var.aws_region
          metrics = [
            [
              {
                label      = "Validation by SourceType/Result"
                expression = "SEARCH('{COA/Sources,SourceType,Result} MetricName=\"ConnectionValidation\"', 'Sum', 300)"
                region     = var.aws_region
              },
            ],
          ]
          yAxis = { left = { label = "count", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 16
        properties = {
          view   = "timeSeries"
          title  = "Enrichment review — approved / rejected + acceptance rate"
          region = var.aws_region
          metrics = [
            [
              {
                label      = "Approved"
                expression = "SEARCH('{COA/Sources,ReviewScope} MetricName=\"TablesApprovedByReview\"', 'Sum', 300)"
                region     = var.aws_region
              },
            ],
            [
              {
                label      = "Rejected"
                expression = "SEARCH('{COA/Sources,ReviewScope} MetricName=\"TablesRejectedByReview\"', 'Sum', 300)"
                region     = var.aws_region
              },
            ],
            [
              {
                label      = "Acceptance rate"
                expression = "approved / (approved + rejected)"
                yAxis      = "right"
              },
            ],
            [
              {
                label      = "approved"
                expression = "SUM(SEARCH('{COA/Sources,ReviewScope} MetricName=\"TablesApprovedByReview\"', 'Sum', 300))"
                region     = var.aws_region
                visible    = false
                id         = "approved"
              },
            ],
            [
              {
                label      = "rejected"
                expression = "SUM(SEARCH('{COA/Sources,ReviewScope} MetricName=\"TablesRejectedByReview\"', 'Sum', 300))"
                region     = var.aws_region
                visible    = false
                id         = "rejected"
              },
            ],
          ]
          yAxis = {
            left  = { label = "tables", showUnits = false }
            right = { label = "rate", min = 0, max = 1, showUnits = false }
          }
        }
      },
      {
        type   = "text"
        width  = 24
        height = 3
        x      = 0
        y      = 22
        properties = {
          markdown = "## Bedrock (enrichment LLM) — account-wide, not pipeline-isolated\n\n`AWS/Bedrock` metrics are per **ModelId** across the whole account. Sources enrichment and ontology induction\nboth invoke `${var.bedrock_chat_model_id}`, so these series are a **sum of both pipelines**, not sources alone.\nPer-pipeline LLM attribution would require PutMetricData from the enrichment ECS task (an IAM grant it does not have)."
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 25
        properties = {
          view   = "timeSeries"
          title  = "Bedrock latency + errors (account-wide)"
          region = var.aws_region
          metrics = [
            [
              "AWS/Bedrock",
              "InvocationLatency",
              "ModelId",
              var.bedrock_chat_model_id,
              { label = "InvocationLatency avg", region = var.aws_region },
            ],
            [
              "AWS/Bedrock",
              "InvocationLatency",
              "ModelId",
              var.bedrock_chat_model_id,
              { label = "InvocationLatency p90", region = var.aws_region, stat = "p90" },
            ],
            [
              "AWS/Bedrock",
              "InvocationClientErrors",
              "ModelId",
              var.bedrock_chat_model_id,
              {
                label  = "${var.bedrock_chat_model_id} InvocationClientErrors"
                region = var.aws_region
                stat   = "Sum"
                yAxis  = "right"
              },
            ],
            [
              "AWS/Bedrock",
              "InvocationServerErrors",
              "ModelId",
              var.bedrock_chat_model_id,
              {
                label  = "${var.bedrock_chat_model_id} InvocationServerErrors"
                region = var.aws_region
                stat   = "Sum"
                yAxis  = "right"
              },
            ],
            [
              "AWS/Bedrock",
              "InvocationThrottles",
              "ModelId",
              var.bedrock_chat_model_id,
              {
                label  = "${var.bedrock_chat_model_id} InvocationThrottles"
                region = var.aws_region
                stat   = "Sum"
                yAxis  = "right"
              },
            ],
          ]
          yAxis = {
            left  = { label = "ms", showUnits = false }
            right = { label = "errors", showUnits = false }
          }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 25
        properties = {
          view   = "timeSeries"
          title  = "Bedrock token usage (account-wide)"
          region = var.aws_region
          metrics = [
            [
              "AWS/Bedrock",
              "InputTokenCount",
              "ModelId",
              var.bedrock_chat_model_id,
              {
                label  = "${var.bedrock_chat_model_id} InputTokenCount"
                region = var.aws_region
                stat   = "Sum"
              },
            ],
            [
              "AWS/Bedrock",
              "OutputTokenCount",
              "ModelId",
              var.bedrock_chat_model_id,
              {
                label  = "${var.bedrock_chat_model_id} OutputTokenCount"
                region = var.aws_region
                stat   = "Sum"
              },
            ],
          ]
          yAxis = { left = { label = "tokens", showUnits = false } }
        }
      },
      # The vision model of the preprocessing task.
      {
        type   = "text"
        width  = 24
        height = 3
        x      = 0
        y      = 31
        properties = {
          markdown = join("\n", [
            "## Vision model (PDF page reading)",
            "",
            "`AWS/Bedrock` series for `${var.bedrock_vision_model_id}` are account-wide: they include any other workload that invokes this model.",
            "The `${local.sources_metric_namespace}` vision series come from the preprocessing task alone and are summed over `NamespaceId` and `SourceId`.",
            local.vision_price == null
            ? "No list price is recorded for `${var.bedrock_vision_model_id}`, so this dashboard estimates no vision cost."
            : format("The cost estimate uses on-demand list prices of $%.2f per 1M input and $%.2f per 1M output tokens.", local.vision_price.input * 1000, local.vision_price.output * 1000),
          ])
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 34
        properties = {
          view   = "timeSeries"
          title  = "Vision model invocations + errors (account-wide)"
          region = var.aws_region
          metrics = [
            [
              "AWS/Bedrock",
              "Invocations",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label  = "${var.bedrock_vision_model_id} Invocations"
                region = var.aws_region
                stat   = "Sum"
              },
            ],
            [
              "AWS/Bedrock",
              "InvocationThrottles",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label  = "${var.bedrock_vision_model_id} InvocationThrottles"
                region = var.aws_region
                stat   = "Sum"
                yAxis  = "right"
              },
            ],
            [
              "AWS/Bedrock",
              "InvocationClientErrors",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label  = "${var.bedrock_vision_model_id} InvocationClientErrors"
                region = var.aws_region
                stat   = "Sum"
                yAxis  = "right"
              },
            ],
            [
              "AWS/Bedrock",
              "InvocationServerErrors",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label  = "${var.bedrock_vision_model_id} InvocationServerErrors"
                region = var.aws_region
                stat   = "Sum"
                yAxis  = "right"
              },
            ],
          ]
          yAxis = {
            left  = { label = "invocations", showUnits = false }
            right = { label = "errors", showUnits = false }
          }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 34
        properties = {
          view   = "timeSeries"
          title  = "Vision model tokens (account-wide)"
          region = var.aws_region
          metrics = [
            [
              "AWS/Bedrock",
              "InputTokenCount",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label  = "${var.bedrock_vision_model_id} InputTokenCount"
                region = var.aws_region
                stat   = "Sum"
              },
            ],
            [
              "AWS/Bedrock",
              "OutputTokenCount",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label  = "${var.bedrock_vision_model_id} OutputTokenCount"
                region = var.aws_region
                stat   = "Sum"
              },
            ],
          ]
          yAxis = { left = { label = "tokens", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 40
        properties = {
          view   = "timeSeries"
          title  = "Vision page reads by the preprocessing task (Sum, all sources)"
          region = var.aws_region
          metrics = [
            [{
              label      = "Input tokens"
              expression = "SUM(SEARCH('{${local.sources_metric_namespace},NamespaceId,SourceId} MetricName=\"VisionInputTokens\"', 'Sum', 300))"
              region     = var.aws_region
            }],
            [{
              label      = "Output tokens"
              expression = "SUM(SEARCH('{${local.sources_metric_namespace},NamespaceId,SourceId} MetricName=\"VisionOutputTokens\"', 'Sum', 300))"
              region     = var.aws_region
            }],
            [{
              label      = "Invocations"
              expression = "SUM(SEARCH('{${local.sources_metric_namespace},NamespaceId,SourceId} MetricName=\"VisionInvocations\"', 'Sum', 300))"
              region     = var.aws_region
              yAxis      = "right"
            }],
          ]
          yAxis = {
            left  = { label = "tokens", showUnits = false }
            right = { label = "invocations", showUnits = false }
          }
        }
      },
      ], local.vision_price == null ? [{
        type   = "text"
        width  = 12
        height = 6
        x      = 12
        y      = 40
        properties = {
          markdown = join("\n", [
            "### Estimated vision model cost",
            "",
            "No list price is recorded for `${var.bedrock_vision_model_id}` in the Sources stack, so no cost is estimated.",
          ])
        }
        }] : [], local.vision_price == null ? [] : [{
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 40
        properties = {
          view   = "singleValue"
          title  = "Estimated vision model cost from AWS/Bedrock tokens (USD)"
          region = var.aws_region
          metrics = [
            [{ label = "Est. cost (USD)", expression = "vi*${local.vision_price.input}/1000 + vo*${local.vision_price.output}/1000" }],
            [
              "AWS/Bedrock",
              "InputTokenCount",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label   = "${var.bedrock_vision_model_id} InputTokenCount"
                region  = var.aws_region
                stat    = "Sum"
                id      = "vi"
                visible = false
              },
            ],
            [
              "AWS/Bedrock",
              "OutputTokenCount",
              "ModelId",
              var.bedrock_vision_model_id,
              {
                label   = "${var.bedrock_vision_model_id} OutputTokenCount"
                region  = var.aws_region
                stat    = "Sum"
                id      = "vo"
                visible = false
              },
            ],
          ]
          setPeriodToTimeRange = true
        }
      }], [
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 46
        properties = {
          view   = "timeSeries"
          title  = "Scan state machine — execution outcomes (Sum)"
          region = var.aws_region
          metrics = [
            [
              "AWS/States",
              "ExecutionsSucceeded",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "Succeeded", stat = "Sum" },
            ],
            [
              "AWS/States",
              "ExecutionsFailed",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "Failed", stat = "Sum" },
            ],
            [
              "AWS/States",
              "ExecutionsTimedOut",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "TimedOut", stat = "Sum" },
            ],
            [
              "AWS/States",
              "ExecutionsAborted",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "Aborted", stat = "Sum" },
            ],
          ]
          yAxis = { left = { label = "executions", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 46
        properties = {
          view   = "timeSeries"
          title  = "Scan state machine — execution time (ms)"
          region = var.aws_region
          metrics = [
            [
              "AWS/States",
              "ExecutionTime",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "ExecutionTime avg" },
            ],
            [
              "AWS/States",
              "ExecutionTime",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "ExecutionTime p90", stat = "p90" },
            ],
          ]
          yAxis = { left = { label = "ms", showUnits = false } }
        }
      },
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 52
        properties = {
          view   = "singleValue"
          title  = "Failed executions (drill down via the console link)"
          region = var.aws_region
          metrics = [
            [
              "AWS/States",
              "ExecutionsFailed",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "Failed", stat = "Sum" },
            ],
            [
              "AWS/States",
              "ExecutionsTimedOut",
              "StateMachineArn",
              aws_sfn_state_machine.db_scan.arn,
              { label = "TimedOut", stat = "Sum" },
            ],
            [
              {
                label      = "Glue throttles"
                expression = "SEARCH('{COA/Sources,Api} MetricName=\"GlueApiThrottles\"', 'Sum', 300)"
                region     = var.aws_region
              },
            ],
          ]
          setPeriodToTimeRange = true
        }
      },
      {
        type   = "text"
        width  = 12
        height = 6
        x      = 12
        y      = 52
        properties = {
          markdown = "## Drill-downs\n\n**Failed scan executions** — [Step Functions console](https://${var.aws_region}.console.aws.amazon.com/states/home?region=${var.aws_region}#/statemachines/view/${aws_sfn_state_machine.db_scan.arn})\n(filter Executions by status = Failed, then open the failing state's input/output).\n\n**Overlay match rate** — pending #114 (SageMaker Catalog Overlay, M2).\nNo overlay code exists yet, so there is no metric to chart; this widget is a placeholder, not a broken query."
        }
      },
    ])
  })
}

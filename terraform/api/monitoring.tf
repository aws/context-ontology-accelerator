# Monitoring: the cache-invalidation DLQ alarm and SclMonitoring.monitorApi
# (infra/lib/constructs/monitoring.ts, cdk-monitoring-constructs): the P99 latency and 5XX alarms
# and the API dashboard. The app passes no alarm action, so the alarms have none.

locals {
  # The monitoring facade's alarm prefix (prefixed("api")) and the pinned alarmFriendlyName.
  api_alarm_prefix = "${local.name_prefix}-api-RestApi"
  api_metric_dims  = ["ApiName", local.api_name, "Stage", aws_api_gateway_stage.this.stage_name]
}

resource "aws_cloudwatch_metric_alarm" "cache_invalidation_dlq" {
  alarm_name          = "${local.name_prefix}-cache-invalidation-dlq"
  alarm_description   = "Cache-invalidation records landed in the DLQ — authorizer role cache may be serving revoked roles until TTL expiry"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.cache_invalidation_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}

# P99 latency above 5 s and any 5XX fault, for 3 of 3 five-minute periods.
resource "aws_cloudwatch_metric_alarm" "api" {
  for_each = {
    "Latency-P99" = { description = "P99 latency is too high.", label = "P99", metric = "Latency", stat = "p99", threshold = 5000 }
    "Fault-Count" = { description = "Fault count is too high.", label = "5XX Fault", metric = "5XXError", stat = "Sum", threshold = 1 }
  }

  alarm_name          = "${local.api_alarm_prefix}-${each.key}-Warning"
  alarm_description   = each.value.description
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.threshold
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  actions_enabled     = true

  metric_query {
    id          = "m1"
    label       = each.value.label
    return_data = true
    metric {
      namespace   = "AWS/ApiGateway"
      metric_name = each.value.metric
      dimensions  = { ApiName = local.api_name, Stage = aws_api_gateway_stage.this.stage_name }
      period      = 300
      stat        = each.value.stat
    }
  }
}

# The facade's dashboard, widget for widget.
resource "aws_cloudwatch_dashboard" "api" {
  dashboard_name = local.api_name
  dashboard_body = jsonencode({
    start          = "-PT8H"
    periodOverride = "inherit"
    widgets = [
      {
        type       = "text", width = 24, height = 1, x = 0, y = 0
        properties = { markdown = "### API Gateway Endpoint **${local.api_name} ${aws_api_gateway_stage.this.stage_name}**" }
      },
      {
        type = "metric", width = 6, height = 5, x = 0, y = 1
        properties = {
          view   = "timeSeries"
          title  = "TPS"
          region = var.aws_region
          metrics = [
            [{ label = "Count/s", expression = "FILL(requests,0) / PERIOD(requests)" }],
            concat(["AWS/ApiGateway", "Count"], local.api_metric_dims, [{ label = "Count", id = "requests", visible = false, stat = "Sum" }]),
          ]
          yAxis = { left = { min = 0, label = "Count", showUnits = false } }
        }
      },
      {
        type = "metric", width = 6, height = 5, x = 6, y = 1
        properties = {
          view    = "timeSeries"
          title   = "Latency"
          region  = var.aws_region
          metrics = [for p in ["p50", "p90", "p99"] : concat(["AWS/ApiGateway", "Latency"], local.api_metric_dims, [{ label = "${upper(p)} (avg: $${AVG})", stat = p }])]
          annotations = {
            horizontal = [{ label = "P99 > 5000 for 3 datapoints within 15 minutes", value = 5000, yAxis = "left" }]
          }
          yAxis = { left = { min = 0, label = "ms", showUnits = false } }
        }
      },
      {
        type = "metric", width = 6, height = 5, x = 12, y = 1
        properties = {
          view   = "timeSeries"
          title  = "Errors"
          region = var.aws_region
          metrics = [
            concat(["AWS/ApiGateway", "4XXError"], local.api_metric_dims, [{ label = "4XX Error", stat = "Sum" }]),
            concat(["AWS/ApiGateway", "5XXError"], local.api_metric_dims, [{ label = "5XX Fault", stat = "Sum" }]),
          ]
          annotations = {
            horizontal = [{ label = "5XX Fault > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }]
          }
          yAxis = { left = { min = 0, label = "Count", showUnits = false } }
        }
      },
      {
        type = "metric", width = 6, height = 5, x = 18, y = 1
        properties = {
          view   = "timeSeries"
          title  = "Errors (rate)"
          region = var.aws_region
          metrics = [
            concat(["AWS/ApiGateway", "4XXError"], local.api_metric_dims, [{ label = "4XX Error (avg)" }]),
            concat(["AWS/ApiGateway", "5XXError"], local.api_metric_dims, [{ label = "5XX Fault (avg)" }]),
          ]
          yAxis = { left = { min = 0, label = "Rate", showUnits = false } }
        }
      },
    ]
  })
}

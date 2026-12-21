# The AOSS search proxy function (AossSearchProxyFn): AgentCore containers cannot reach the AOSS data
# plane directly, so the runtime's vector search goes through this function, whose role AOSS
# recognizes. Its bundlePython code is built by the CDK (build-lambda-assets.mjs), and the
# SclMonitoring dashboard and alarms watch it.

locals {
  zip_dir = "${path.module}/../build/serve"
  # Read through fileset so `validate` (CI) passes without the zip; the function's precondition
  # fails `plan` until build-lambda-assets.mjs has built it.
  zip_hash    = { for f in fileset(local.zip_dir, "*.zip") : trimsuffix(f, ".zip") => filebase64sha256("${local.zip_dir}/${f}") }
  zip_missing = "No Lambda zip in terraform/build/serve: run `node terraform/scripts/build-lambda-assets.mjs serve` before plan."

  proxy_function_name = "${local.name_prefix}-aoss-search-proxy"
}

resource "aws_iam_role" "aoss_proxy" {
  name_prefix = substr("${local.stack_name}-AossSearchProxyFnServiceRole", 0, 38)
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

# ManagedPolicyArns of the role: basic execution, plus VPC access because the function is in the VPC.
resource "aws_iam_role_policy_attachment" "aoss_proxy" {
  for_each   = toset(["AWSLambdaBasicExecutionRole", "AWSLambdaVPCAccessExecutionRole"])
  role       = aws_iam_role.aoss_proxy.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/${each.key}"
}

resource "aws_iam_role_policy" "aoss_proxy" {
  name = "AossSearchProxyFnServiceRoleDefaultPolicy68C1F33E"
  role = aws_iam_role.aoss_proxy.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "aoss:APIAccessAll", Effect = "Allow", Resource = local.collection_arn }]
  })
}

resource "aws_lambda_function" "aoss_proxy" {
  function_name    = local.proxy_function_name
  role             = aws_iam_role.aoss_proxy.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "index.handler"
  filename         = "${local.zip_dir}/AossSearchProxyFn.zip"
  source_code_hash = lookup(local.zip_hash, "AossSearchProxyFn", null)
  timeout          = 30
  memory_size      = 512

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "AossSearchProxyFn")
      error_message = local.zip_missing
    }
  }

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({ OPENSEARCH_ENDPOINT = local.opensearch_endpoint }, local.brand_env)
  }

  # CloudFormation creates the role and its policies first (DependsOn); Lambda needs the VPC access
  # policy to create the ENI.
  depends_on = [aws_iam_role_policy_attachment.aoss_proxy, aws_iam_role_policy.aoss_proxy]
}

# AOSS rejects an update that only removes the description: keep it in step with the CDK.
resource "aws_opensearchserverless_access_policy" "proxy" {
  name        = local.aoss_policy_names["proxy-read-only"]
  type        = "data"
  description = "Read-only data access for AOSS search proxy Lambda"
  policy      = jsonencode([{ Rules = local.aoss_read_rules, Principal = [aws_iam_role.aoss_proxy.arn] }])
}

# Monitoring: SclMonitoring.monitorLambda and monitorShaclValidationErrors
# (infra/lib/constructs/monitoring.ts) and the stack's two committed-run alarms. The app passes no
# alarm action, so the alarms have none.

locals {
  # The function's metric lines as [<metric>, <options>], completed to
  # ["AWS/Lambda", <metric>, "FunctionName", <function>, <options>]; a math expression is [<options>].
  lambda_widgets = [
    { x = 0, y = 1, width = 6, title = "TPS", unit = "Rate", metrics = [
      [{ label = "TPS", expression = "FILL(requests,0) / PERIOD(requests)" }],
      ["Invocations", { label = "Invocations", id = "requests", visible = false, stat = "Sum" }],
    ] },
    { x = 6, y = 1, width = 6, title = "Latency", unit = "ms", metrics = [for p in ["50", "90", "99"] :
      ["Duration", { label = "P${p} (avg: $${AVG})", stat = "p${p}" }]
    ] },
    { x = 12, y = 1, width = 6, title = "Errors (rate)", unit = "Rate", metrics = [["Errors", { label = "Faults (avg)" }]] },
    { x = 18, y = 1, width = 6, title = "Rates", unit = "Rate", metrics = [
      ["Throttles", { label = "Throttles (avg)" }],
      ["ProvisionedConcurrencySpilloverInvocations", { label = "Provisioned Concurrency Spillovers (avg)" }],
    ] },
    { x = 0, y = 6, width = 8, title = "Invocations", unit = "Count", alarm = "Throttles", metrics = [
      ["Invocations", { label = "Invocations", stat = "Sum" }],
      ["Throttles", { label = "Throttles", stat = "Sum" }],
      ["ConcurrentExecutions", { label = "Concurrent", stat = "Maximum" }],
      ["ProvisionedConcurrencySpilloverInvocations", { label = "Provisioned Concurrency Spillovers", stat = "Sum" }],
    ] },
    { x = 8, y = 6, width = 8, title = "Errors", unit = "Count", alarm = "Faults", metrics = [["Errors", { label = "Faults", stat = "Sum" }]] },
    { x = 16, y = 11, width = 8, title = "Iterator", unit = "ms", metrics = [["IteratorAge", { label = "Iterator Age", stat = "Maximum" }]] },
  ]
}

resource "aws_cloudwatch_dashboard" "serve" {
  dashboard_name = local.stack_name
  dashboard_body = jsonencode({
    start          = "-PT8H"
    periodOverride = "inherit"
    widgets = concat(
      [{
        type       = "text", width = 24, height = 1, x = 0, y = 0
        properties = { markdown = "### Lambda Function **[${local.proxy_function_name}](https://${var.aws_region}.console.aws.amazon.com/lambda/home?region=${var.aws_region}#/functions/${local.proxy_function_name})**" }
      }],
      [for w in local.lambda_widgets : {
        type = "metric", width = w.width, height = 5, x = w.x, y = w.y
        properties = merge(
          {
            view    = "timeSeries"
            title   = w.title
            region  = var.aws_region
            metrics = [for m in w.metrics : concat(slice(["AWS/Lambda", m[0], "FunctionName", local.proxy_function_name], 0, length(m) == 1 ? 0 : 4), [m[length(m) - 1]])]
          },
          can(w.alarm) ? { annotations = { horizontal = [{ label = "${w.alarm} > 1 for 3 datapoints within 15 minutes", value = 1, yAxis = "left" }] } } : {},
          { yAxis = { left = { min = 0, label = w.unit, showUnits = false } } },
        )
      }],
      # monitorShaclValidationErrors: the runtime validator's error reasons, summed.
      [
        {
          type       = "text", width = 24, height = 1, x = 0, y = 16
          properties = { markdown = "### shacl-validation-errors" }
        },
        {
          type = "metric", width = 24, height = 5, x = 0, y = 17
          properties = {
            view   = "timeSeries"
            title  = "SHACL Validation Errors"
            region = var.aws_region
            metrics = concat(
              [[{ label = "SHACL validation errors", expression = local.shacl_errors_expression }]],
              [for m in local.shacl_error_reasons : ["COA/Serve", "ShaclValidations", "Reason", m.reason, { label = m.reason, id = m.id, visible = false, stat = "Sum" }]],
            )
            annotations = { horizontal = [{ label = "SHACL validation errors >= 5 for 1 datapoints within 5 minutes", value = 5, yAxis = "left" }] }
            yAxis       = {}
          }
        },
      ],
    )
  })

  # Created after the function, which it names (CloudFormation: Ref to the function).
  depends_on = [aws_lambda_function.aoss_proxy]
}

resource "aws_cloudwatch_metric_alarm" "aoss_proxy" {
  for_each = {
    Fault     = { metric = "Errors", label = "Faults", description = "Fault count is too high." }
    Throttled = { metric = "Throttles", label = "Throttles", description = "Throttled count is too high." }
  }

  alarm_name          = "${local.stack_name}-${local.proxy_function_name}-${each.key}-Count-Warning"
  alarm_description   = each.value.description
  comparison_operator = "GreaterThanThreshold"
  threshold           = 1
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  actions_enabled     = true

  metric_query {
    id          = "m1"
    label       = each.value.label
    return_data = true
    metric {
      namespace   = "AWS/Lambda"
      metric_name = each.value.metric
      dimensions  = { FunctionName = aws_lambda_function.aoss_proxy.function_name }
      period      = 300
      stat        = "Sum"
    }
  }
}

# SHACL runtime validation: validator_error, validator_timeout and validator_saturated are failures of
# the validator itself (the other reasons are benign skips); FILL keeps one sparse series from
# making the sum missing.
locals {
  # A list, to keep the CDK's order (a map would sort the ids).
  shacl_error_reasons = [
    { id = "err", reason = "validator_error" },
    { id = "timeouts", reason = "validator_timeout" },
    { id = "saturated", reason = "validator_saturated" },
  ]
  shacl_errors_expression = "FILL(err,0) + FILL(timeouts,0) + FILL(saturated,0)"
}

resource "aws_cloudwatch_metric_alarm" "shacl_validation_errors" {
  alarm_name          = "${local.stack_name}-shacl-validation-errors-Warning"
  alarm_description   = "Threshold of 5 has been breached."
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 5
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  treat_missing_data  = "notBreaching"
  actions_enabled     = true

  metric_query {
    id          = "expr_1"
    expression  = local.shacl_errors_expression
    label       = "SHACL validation errors"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = local.shacl_error_reasons
    content {
      id          = metric_query.value.id
      label       = metric_query.value.reason
      return_data = false
      metric {
        namespace   = "COA/Serve"
        metric_name = "ShaclValidations"
        dimensions  = { Reason = metric_query.value.reason }
        period      = 300
        stat        = "Sum"
      }
    }
  }
}

# Committed-run visibility: discrete EMF events from the runtime, so missing data is normal.
resource "aws_cloudwatch_metric_alarm" "committed_run" {
  for_each = {
    "source-inventory-unavailable"   = { metric = "SourceInventoryUnavailable", description = "Document readers returned nothing because the namespace's document sources could not be read. The source_inventory_unavailable log line names the reason." }
    "statement-source-filter-failed" = { metric = "StatementSourceFilterFailed", description = "A GraphRAG statement query could not be narrowed to the committed runs, so answers can hold fewer documents. See the statement_source_filter_failed log line." }
  }

  alarm_name          = "${local.stack_name}-${each.key}"
  alarm_description   = each.value.description
  namespace           = "COA/Serve"
  metric_name         = each.value.metric
  statistic           = "Sum"
  period              = 300
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
}

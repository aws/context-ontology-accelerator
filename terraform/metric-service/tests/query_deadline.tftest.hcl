mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
}
mock_provider "archive" {}

variables {
  resource_prefix             = "demo"
  env                         = "dev"
  aws_region                  = "us-east-1"
  query_integration_timeout_s = 120
}

run "handler_budget" {
  command = plan
  plan_options {
    target = [aws_lambda_function.fn["MetricApiFn"]]
  }
  assert {
    condition     = local.functions.MetricApiFn.timeout == 150 && local.functions.MetricApiFn.env.QUERY_INTEGRATION_TIMEOUT_S == "120"
    error_message = "The runtime must receive the configured integration budget, with the Lambda timeout leaving time to return."
  }
}

run "direct_budget_and_memory" {
  command = plan
  plan_options {
    target = [aws_lambda_function.fn["MetricApiFn"]]
  }
  assert {
    condition     = local.functions.MetricApiFn.memory == 1769 && local.functions.MetricApiFn.env.METRIC_MCP_BUDGET_S == "140" && local.functions.MetricApiFn.env.METRIC_GRAPH_SOURCE_TIMEOUT_S == "145"
    error_message = "The metric API runs with 1769 MB, a 140 s direct budget and a 145 s graph source ceiling."
  }
}

run "direct_budget_follows_a_lower_timeout" {
  command = plan
  variables {
    metric_api_timeout_s = 130
  }
  plan_options {
    target = [aws_lambda_function.fn["MetricApiFn"]]
  }
  assert {
    condition     = local.functions.MetricApiFn.timeout == 130 && local.functions.MetricApiFn.env.METRIC_MCP_BUDGET_S == "125"
    error_message = "The default direct budget stays 5 s under the Lambda timeout."
  }
}

run "timeout_without_room_for_the_rest_integration_is_refused" {
  command = plan
  variables {
    metric_api_timeout_s = 120
    metric_mcp_budget_s  = 100
  }
  plan_options {
    target = [aws_lambda_function.fn["MetricApiFn"]]
  }
  expect_failures = [var.metric_api_timeout_s]
}

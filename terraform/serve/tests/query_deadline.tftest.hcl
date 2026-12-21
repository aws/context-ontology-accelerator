mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
}
mock_provider "awscc" {}

override_data {
  target = data.aws_ssm_parameter.network["vpc-cidr"]
  values = { insecure_value = "10.0.0.0/16" }
}

variables {
  resource_prefix             = "demo"
  env                         = "dev"
  aws_region                  = "us-east-1"
  query_integration_timeout_s = 120
  context_manager_image_uri   = "123456789012.dkr.ecr.us-east-1.amazonaws.com/demo:latest"
}

run "handler_budget" {
  command = plan
  plan_options {
    target = [aws_bedrockagentcore_agent_runtime.context_manager]
  }
  assert {
    condition     = local.runtime_environment.QUERY_INTEGRATION_TIMEOUT_S == "120" && !contains(keys(local.runtime_environment), "LOG_LEVEL")
    error_message = "The runtime must receive the configured integration budget."
  }
}

run "default_handler_budget" {
  command = plan
  variables {
    query_integration_timeout_s = 29
  }
  plan_options {
    target = [aws_bedrockagentcore_agent_runtime.context_manager]
  }
  assert {
    condition     = local.runtime_environment.LOG_LEVEL == "INFO" && !contains(keys(local.runtime_environment), "QUERY_INTEGRATION_TIMEOUT_S")
    error_message = "The default runtime uses its implicit metric timeout."
  }
}

run "metric_api_invoked_directly" {
  command = plan
  plan_options {
    target = [aws_bedrockagentcore_agent_runtime.context_manager]
  }
  assert {
    condition     = local.runtime_environment.METRIC_SERVICE_LAMBDA_ARN == "arn:aws:lambda:us-east-1:123456789012:function:demo-dev-metric-api" && local.runtime_environment.RESOLVE_TIMEOUT_S == "200" && !contains(keys(local.runtime_environment), "SERVE_TIER1_ROUTE_SECONDS") && !contains(keys(local.runtime_environment), "COA_EVALUATE_API_URL")
    error_message = "Serve names the metric API function, caps a request at 200 s and sets no route cap and no API Gateway route."
  }
  assert {
    condition     = length([for s in local.runtime_statements : s if try(s.Sid, "") == "InvokeMetricApiDirect"]) == 1 && [for s in local.runtime_statements : s if try(s.Sid, "") == "InvokeMetricApiDirect"][0].Resource == "arn:aws:lambda:us-east-1:123456789012:function:demo-dev-metric-api"
    error_message = "The runtime role may invoke the metric API function and no other, with no wildcard."
  }
}

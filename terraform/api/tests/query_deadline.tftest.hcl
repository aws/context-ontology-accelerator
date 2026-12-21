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
  resource_prefix = "demo"
  env             = "dev"
  aws_region      = "us-east-1"
}

run "extended_regional_metric_routes" {
  command = plan
  variables {
    api_endpoint_type           = "REGIONAL"
    query_integration_timeout_s = 60
  }
  plan_options {
    target = [aws_api_gateway_rest_api.this]
  }
  assert {
    condition     = one(one(aws_api_gateway_rest_api.this.endpoint_configuration).types) == "REGIONAL"
    error_message = "The extended query integration requires a Regional REST API."
  }
  assert {
    condition = alltrue([for path in ["/namespaces/{namespaceId}/evaluate-metrics", "/namespaces/{namespaceId}/evaluate-metrics/compile"] :
      local.api_paths[path].post["x-amazon-apigateway-integration"].timeoutInMillis == 60000
    ])
    error_message = "Metric evaluation and compile use the configured integration timeout."
  }
  assert {
    condition = alltrue([for path in ["/namespaces/{namespaceId}/query", "/namespaces/{namespaceId}/translate"] :
      !contains(keys(local.api_paths[path].post["x-amazon-apigateway-integration"]), "timeoutInMillis")
    ])
    error_message = "Query and translate use the baseline integration timeout."
  }
}

run "edge_budget_above_29_rejected" {
  command = plan
  variables {
    query_integration_timeout_s = 60
  }
  plan_options {
    target = [aws_api_gateway_rest_api.this]
  }
  expect_failures = [var.query_integration_timeout_s]
}

run "default_edge_budget" {
  command = plan
  plan_options {
    target = [aws_api_gateway_rest_api.this]
  }
  assert {
    condition     = one(one(aws_api_gateway_rest_api.this.endpoint_configuration).types) == "EDGE" && !contains(keys(local.api_paths["/namespaces/{namespaceId}/query"].post["x-amazon-apigateway-integration"]), "timeoutInMillis")
    error_message = "The default API keeps the standard edge integration timeout."
  }
}

# deployment_mode = "private" (#1769): the Context Manager runtime and its DEFAULT endpoint are
# locked to COA's bedrock-agentcore endpoint.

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

override_data {
  target = data.aws_ssm_parameter.agentcore_vpce[0]
  values = { insecure_value = "vpce-0123456789abcdef0" }
}

variables {
  resource_prefix           = "demo"
  env                       = "dev"
  aws_region                = "us-east-1"
  context_manager_image_uri = "123456789012.dkr.ecr.us-east-1.amazonaws.com/demo:latest"
}

run "public_mode_has_no_policies" {
  command = plan
  plan_options {
    target = [aws_bedrockagentcore_resource_policy.vpce_only_runtime, aws_bedrockagentcore_resource_policy.vpce_only_endpoint]
  }
  assert {
    condition     = length(aws_bedrockagentcore_resource_policy.vpce_only_runtime) + length(aws_bedrockagentcore_resource_policy.vpce_only_endpoint) == 0
    error_message = "Public mode adds no AgentCore resource policies."
  }
}

# The runtime ARN is unknown at plan (override_during = plan needs Terraform 1.11), so the policy
# text is not known either. local.vpce_only_statements is each policy without its Resource, as
# infra/lib/utils/agentcore-policy.ts.
run "private_mode_locks_runtime_and_endpoint" {
  command = plan
  variables {
    deployment_mode = "private"
  }
  plan_options {
    target = [aws_bedrockagentcore_resource_policy.vpce_only_runtime, aws_bedrockagentcore_resource_policy.vpce_only_endpoint]
  }
  assert {
    condition     = length(aws_bedrockagentcore_resource_policy.vpce_only_runtime) == 1 && length(aws_bedrockagentcore_resource_policy.vpce_only_endpoint) == 1
    error_message = "Private mode locks the runtime and its DEFAULT endpoint."
  }
  assert {
    condition     = [for st in local.vpce_only_statements : st.Effect] == ["Allow", "Deny"] && alltrue([for st in local.vpce_only_statements : st.Principal == "*" && st.Action == "bedrock-agentcore:InvokeAgentRuntime*"])
    error_message = "Allow, then an explicit Deny for everyone, on every invoke action (InvokeAgentRuntime*)."
  }
  assert {
    condition = (
      local.vpce_only_statements[0].Condition.StringEquals["aws:SourceVpce"] == "vpce-0123456789abcdef0" &&
      local.vpce_only_statements[1].Condition.StringNotEquals["aws:SourceVpce"] == "vpce-0123456789abcdef0"
    )
    error_message = "The Deny covers every source other than COA's bedrock-agentcore endpoint."
  }
}

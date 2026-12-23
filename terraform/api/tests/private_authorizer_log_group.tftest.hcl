# deployment_mode = "private" (#1769): the authorizer's log group that Lambda left behind (an
# environment that ran in public mode) is adopted, not created again.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "vpce-0123456789abcdef0" }
  }
  mock_data "aws_cloudwatch_log_groups" {
    defaults = { log_group_names = [] }
  }
}
mock_provider "archive" {}

variables {
  resource_prefix = "demo"
  env             = "dev"
  aws_region      = "us-east-1"
}

run "public_mode_reads_and_adopts_nothing" {
  command = plan
  assert {
    condition     = length(data.aws_cloudwatch_log_groups.private_authorizer_leftover) == 0 && length(aws_cloudwatch_log_group.private_authorizer) == 0
    error_message = "Public mode neither looks for nor manages the authorizer's log group."
  }
  assert {
    condition     = length(local.private_authorizer_log_group_leftover) == 0
    error_message = "Public mode imports nothing."
  }
}

run "private_mode_new_environment_creates_the_group" {
  command = plan
  variables {
    deployment_mode = "private"
    ui_domain       = "coa.corp.example.com"
  }
  assert {
    condition     = length(local.private_authorizer_log_group_leftover) == 0 && aws_cloudwatch_log_group.private_authorizer[0].name == "/aws/lambda/demo-dev-authorizer"
    error_message = "With no leftover group, private mode creates /aws/lambda/<prefix>-<env>-authorizer."
  }
  assert {
    condition     = aws_cloudwatch_log_group.private_authorizer[0].skip_destroy
    error_message = "As the CDK's Custom::LogRetention, the group stays on a destroy or a switch back to public mode."
  }
}

run "private_mode_adopts_the_leftover_group" {
  command = plan
  variables {
    deployment_mode = "private"
    ui_domain       = "coa.corp.example.com"
  }
  override_data {
    target = data.aws_cloudwatch_log_groups.private_authorizer_leftover[0]
    # The prefix search also returns a longer name, which must not be imported.
    values = { log_group_names = ["/aws/lambda/demo-dev-authorizer", "/aws/lambda/demo-dev-authorizer-old"] }
  }
  # A mock provider cannot import; this stands in for the group AWS would return.
  override_resource {
    target = aws_cloudwatch_log_group.private_authorizer[0]
    values = {
      name = "/aws/lambda/demo-dev-authorizer"
      arn  = "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/demo-dev-authorizer"
    }
  }
  assert {
    condition     = local.private_authorizer_log_group_leftover == toset(["/aws/lambda/demo-dev-authorizer"])
    error_message = "Private mode imports the exact leftover group, and only that one."
  }
  # A created group's arn is unknown at plan; only an imported one carries the override's arn. So
  # without the import block (or with a wrong to/id) this condition cannot be evaluated and the run fails.
  assert {
    condition     = aws_cloudwatch_log_group.private_authorizer[0].arn == "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/demo-dev-authorizer"
    error_message = "The leftover group is imported into private_authorizer[0], not created again."
  }
}

# deployment_mode = "private" (#1769): the front door network pieces exist only in private mode.

mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = {
      names    = ["us-east-1a", "us-east-1b"]
      zone_ids = ["use1-az1", "use1-az2"]
    }
  }
  mock_data "aws_vpc_endpoint_service" {
    defaults = { availability_zones = ["us-east-1a", "us-east-1b"] }
  }
}
mock_provider "awscc" {}

variables {
  resource_prefix    = "demo"
  env                = "dev"
  aws_region         = "us-east-1"
  availability_zones = ["us-east-1a", "us-east-1b"]
}

run "public_mode_adds_nothing" {
  command = plan
  assert {
    condition     = length(aws_security_group.front_door_alb) == 0 && length(awscc_ec2_vpc_endpoint.front_door) == 0
    error_message = "Public mode must not create front door security groups or endpoints."
  }
  assert {
    condition     = length(aws_ssm_parameter.front_door_vpce) == 0 && length(aws_ssm_parameter.front_door_export) == 0
    error_message = "Public mode must not publish front door parameters."
  }
}

run "private_mode_endpoints_and_groups" {
  command = plan
  variables {
    deployment_mode = "private"
    ingress_cidrs   = ["10.20.0.0/16", "192.168.1.0/24"]
  }
  assert {
    condition     = toset(keys(awscc_ec2_vpc_endpoint.front_door)) == toset(["ExecuteApi", "S3InterfaceEndpoint"])
    error_message = "Private mode adds the execute-api and S3 interface endpoints."
  }
  assert {
    condition     = alltrue([for ep in awscc_ec2_vpc_endpoint.front_door : ep.private_dns_enabled == false])
    error_message = "The front door endpoints are reached by IP, private DNS off."
  }
  assert {
    condition     = toset(keys(aws_vpc_security_group_ingress_rule.front_door_alb)) == toset(["10.20.0.0/16", "192.168.1.0/24"])
    error_message = "The ALB accepts 443 from the ingress CIDRs only."
  }
  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.front_door_endpoint_from_alb) == 1 && aws_vpc_security_group_ingress_rule.front_door_endpoint_from_alb[0].cidr_ipv4 == null
    error_message = "The endpoints admit 443 from the ALB security group only, no CIDR."
  }
  assert {
    condition     = toset(keys(aws_ssm_parameter.front_door_vpce)) == toset(["execute-api", "s3", "bedrock-agentcore"])
    error_message = "Private mode publishes the three endpoint IDs."
  }
}

run "private_mode_requires_ingress_cidrs" {
  command = plan
  variables {
    deployment_mode = "private"
  }
  expect_failures = [var.ingress_cidrs]
}

run "open_ingress_rejected" {
  command = plan
  variables {
    deployment_mode = "private"
    ingress_cidrs   = ["0.0.0.0/0"]
  }
  expect_failures = [var.ingress_cidrs]
}

run "open_ipv6_ingress_rejected" {
  command = plan
  variables {
    deployment_mode = "private"
    ingress_cidrs   = ["::0/0"]
  }
  expect_failures = [var.ingress_cidrs]
}

run "any_zero_prefix_rejected" {
  command = plan
  variables {
    deployment_mode = "private"
    ingress_cidrs   = ["10.0.0.0/16", "10.0.0.0/0"]
  }
  expect_failures = [var.ingress_cidrs]
}

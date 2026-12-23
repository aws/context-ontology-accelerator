# Network stack: the hand-maintained Terraform twin of
# infra/lib/stacks/foundation/network-stack.ts (created-VPC mode; of the cross-network JDBC modes,
# VPC peering only, in jdbc.tf).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"
  stack_name  = "${local.name_prefix}-network"
  vpc_name    = "${local.name_prefix}-vpc"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "foundation"
  }

  # awscc resources take tags as a list of {key, value}; awscc_named_tags[name] adds a Name tag.
  awscc_tags = [for k, v in local.common_tags : { key = k, value = v }]
  awscc_named_tags = { for name in concat(
    [local.vpc_name],
    [for i in range(length(local.azs)) : "${local.stack_name}/Vpc/PublicSubnet${i + 1}"],
    [for i in range(length(local.azs)) : "${local.stack_name}/Vpc/PrivateSubnet${i + 1}"],
  ) : name => [for k, v in merge(local.common_tags, { Name = name }) : { key = k, value = v }] }
  awscc_vpc_tags = local.awscc_named_tags[local.vpc_name]

  # The AZs the CDK app pins: resolveAgentCoreAzNames and resolveEndpointServiceAzNames in
  # infra/lib/utils/agentcore-az.ts; see ../README.md.
  agentcore_az_ids = lookup(var.agentcore_az_ids, var.aws_region, null)
  restricted       = local.agentcore_az_ids != null
  aoss_az_names    = local.restricted ? data.aws_vpc_endpoint_service.aoss[0].availability_zones : []
  agentcore_az_names = local.restricted ? sort(
    length(local.aoss_az_names) > 0
    ? setintersection(data.aws_availability_zones.agentcore[0].names, local.aoss_az_names)
    : data.aws_availability_zones.agentcore[0].names
  ) : []
  resolved_azs = (local.restricted
    ? slice(local.agentcore_az_names, 0, min(2, length(local.agentcore_az_names)))
  : slice(data.aws_availability_zones.available.names, 0, 2))
  azs = length(var.availability_zones) > 0 ? var.availability_zones : local.resolved_azs

  # CDK hands out /24s in order: one public subnet per AZ, then one private subnet per AZ.
  subnet_newbits = 24 - tonumber(split("/", var.vpc_cidr)[1])
}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_availability_zones" "agentcore" {
  count = local.restricted ? 1 : 0
  state = "available"

  filter {
    name   = "zone-id"
    values = local.agentcore_az_ids
  }
  filter {
    name   = "zone-type"
    values = ["availability-zone"]
  }
}

data "aws_vpc_endpoint_service" "aoss" {
  count        = local.restricted ? 1 : 0
  service_name = "com.amazonaws.${var.aws_region}.aoss"
}

resource "awscc_ec2_vpc" "main" {
  cidr_block           = var.vpc_cidr
  enable_dns_hostnames = true
  enable_dns_support   = true
  instance_tenancy     = "default"
  tags                 = local.awscc_vpc_tags

  lifecycle {
    # resolveAgentCoreAzNames fails the synth when fewer than two zones qualify.
    precondition {
      condition     = length(var.availability_zones) > 0 || !local.restricted || length(local.agentcore_az_names) >= 2
      error_message = "Region ${var.aws_region} has fewer than two AgentCore- and AOSS-supported AZs for this account (${join(", ", local.agentcore_az_names)})."
    }
    # validateVpcCidr in network-stack.ts: one public and one private /24 per AZ.
    precondition {
      condition     = local.subnet_newbits >= 0 && pow(2, local.subnet_newbits) >= 2 * length(local.azs)
      error_message = "vpc_cidr ${var.vpc_cidr} is too small: ${length(local.azs)} AZs need ${2 * length(local.azs)} /24 subnets (use /${24 - ceil(log(2 * length(local.azs), 2))} or larger)."
    }
  }
}

resource "awscc_ec2_internet_gateway" "main" {
  tags = local.awscc_vpc_tags
}

resource "awscc_ec2_vpc_gateway_attachment" "main" {
  internet_gateway_id = awscc_ec2_internet_gateway.main.id
  vpc_id              = awscc_ec2_vpc.main.id
}

# Public subnets: default route to the internet gateway.

resource "aws_subnet" "public" {
  count = length(local.azs)

  availability_zone       = local.azs[count.index]
  cidr_block              = cidrsubnet(var.vpc_cidr, local.subnet_newbits, count.index)
  map_public_ip_on_launch = true
  vpc_id                  = awscc_ec2_vpc.main.id

  tags = {
    Name                  = "${local.stack_name}/Vpc/PublicSubnet${count.index + 1}"
    "aws-cdk:subnet-name" = "Public"
    "aws-cdk:subnet-type" = "Public"
  }
}

resource "awscc_ec2_route_table" "public" {
  count = length(local.azs)

  vpc_id = awscc_ec2_vpc.main.id
  tags   = local.awscc_named_tags["${local.stack_name}/Vpc/PublicSubnet${count.index + 1}"]
}

resource "awscc_ec2_subnet_route_table_association" "public" {
  count = length(local.azs)

  route_table_id = awscc_ec2_route_table.public[count.index].id
  subnet_id      = aws_subnet.public[count.index].id
}

resource "awscc_ec2_route" "public_default" {
  count = length(local.azs)

  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = awscc_ec2_internet_gateway.main.id
  route_table_id         = awscc_ec2_route_table.public[count.index].id

  depends_on = [awscc_ec2_vpc_gateway_attachment.main]
}

# natGateways: 1. A single NAT gateway in the first public subnet serves every private subnet.
resource "awscc_ec2_eip" "nat" {
  domain = "vpc"
  tags   = local.awscc_named_tags["${local.stack_name}/Vpc/PublicSubnet1"]
}

resource "awscc_ec2_nat_gateway" "main" {
  allocation_id = awscc_ec2_eip.nat.allocation_id
  subnet_id     = aws_subnet.public[0].id
  tags          = local.awscc_named_tags["${local.stack_name}/Vpc/PublicSubnet1"]

  depends_on = [awscc_ec2_route.public_default[0], awscc_ec2_subnet_route_table_association.public[0]]
}

# Private subnets (PRIVATE_WITH_EGRESS): default route to the NAT gateway.

resource "aws_subnet" "private" {
  count = length(local.azs)

  availability_zone       = local.azs[count.index]
  cidr_block              = cidrsubnet(var.vpc_cidr, local.subnet_newbits, length(local.azs) + count.index)
  map_public_ip_on_launch = false
  vpc_id                  = awscc_ec2_vpc.main.id

  tags = {
    Name                  = "${local.stack_name}/Vpc/PrivateSubnet${count.index + 1}"
    "aws-cdk:subnet-name" = "Private"
    "aws-cdk:subnet-type" = "Private"
  }
}

resource "awscc_ec2_route_table" "private" {
  count = length(local.azs)

  vpc_id = awscc_ec2_vpc.main.id
  tags   = local.awscc_named_tags["${local.stack_name}/Vpc/PrivateSubnet${count.index + 1}"]
}

resource "awscc_ec2_subnet_route_table_association" "private" {
  count = length(local.azs)

  route_table_id = awscc_ec2_route_table.private[count.index].id
  subnet_id      = aws_subnet.private[count.index].id
}

resource "awscc_ec2_route" "private_default" {
  count = length(local.azs)

  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = awscc_ec2_nat_gateway.main.id
  route_table_id         = awscc_ec2_route_table.private[count.index].id
}

# Service discovery and the SSM contract for CDK apps outside this one.

resource "aws_service_discovery_private_dns_namespace" "services" {
  name = "${local.name_prefix}-services.local"
  vpc  = awscc_ec2_vpc.main.id
}

resource "aws_ssm_parameter" "vpc_id" {
  name        = "/${var.resource_prefix}/${var.env}/network/vpc-id"
  description = "SemanticContext VPC ID"
  type        = "String"
  value       = awscc_ec2_vpc.main.id
}

resource "aws_ssm_parameter" "private_subnet_ids" {
  name        = "/${var.resource_prefix}/${var.env}/network/private-subnet-ids"
  description = "SemanticContext private subnet IDs (with egress), comma-separated"
  type        = "String"
  value       = join(",", aws_subnet.private[*].id)
}

# Terraform-only: published for other Terraform roots; CDK passes this as a CloudFormation export.
# One parameter per network export the other stacks import (the vpc-id and private-subnet-ids
# parameters above cover the VPC id and the private subnets).
resource "aws_ssm_parameter" "export" {
  for_each = {
    "vpc-cidr"                               = { value = awscc_ec2_vpc.main.cidr_block, description = "SemanticContext VPC CIDR" }
    "aoss-vpc-endpoint-id"                   = { value = awscc_ec2_vpc_endpoint.interface["Aoss"].id, description = "OpenSearch Serverless data-plane (aoss-data) interface endpoint ID" }
    "service-namespace-id"                   = { value = aws_service_discovery_private_dns_namespace.services.id, description = "Shared Cloud Map namespace ID" }
    "service-namespace-arn"                  = { value = aws_service_discovery_private_dns_namespace.services.arn, description = "Shared Cloud Map namespace ARN" }
    "service-namespace-name"                 = { value = aws_service_discovery_private_dns_namespace.services.name, description = "Shared Cloud Map namespace name" }
    "neptune-security-group-id"              = { value = aws_security_group.neptune.id, description = "Neptune security group ID" }
    "ecs-security-group-id"                  = { value = aws_security_group.ecs.id, description = "ECS Fargate tasks security group ID" }
    "lambda-security-group-id"               = { value = aws_security_group.lambda.id, description = "Lambda functions security group ID" }
    "authorizer-security-group-id"           = { value = aws_security_group.authorizer.id, description = "API authorizer security group ID" }
    "discovery-ocsp-security-group-id"       = { value = aws_security_group.discovery_ocsp.id, description = "Snowflake discovery OCSP egress security group ID" }
    "sparql-source-egress-security-group-id" = { value = aws_security_group.sparql_source_egress.id, description = "Graph source SPARQL endpoint egress security group ID" }
    "aoss-security-group-id"                 = { value = aws_security_group.aoss.id, description = "AOSS VPC endpoint security group ID" }
    "connector-security-group-id"            = { value = aws_security_group.connector.id, description = "Glue Connection / Athena connector security group ID" }
  }

  name        = "/${var.resource_prefix}/${var.env}/network/${each.key}"
  description = each.value.description
  type        = "String"
  value       = each.value.value
}

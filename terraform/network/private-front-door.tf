# Private front door network pieces (deployment_mode = "private", #1769), as the CDK's
# PrivateFrontDoorNetwork (infra/lib/constructs/private-front-door-network.ts): the ALB and
# endpoint security groups (the endpoints admit only the ALB), and the execute-api and S3 interface endpoints with private DNS
# off, which the internal ALB reaches by IP. Nothing here exists in public mode.

locals {
  private_mode = var.deployment_mode == "private"
  # Keyed as the CDK construct ids.
  front_door_endpoints = local.private_mode ? {
    ExecuteApi          = "execute-api"
    S3InterfaceEndpoint = "s3"
  } : {}
  front_door_path = "${local.stack_name}/PrivateFrontDoor"
}

resource "aws_security_group" "front_door_alb" {
  count = local.private_mode ? 1 : 0

  description = "COA private front door ALB: 443 from customer CIDRs only"
  vpc_id      = awscc_ec2_vpc.main.id
  tags        = { Name = "${local.front_door_path}/AlbSG" }
}

resource "aws_security_group" "front_door_endpoint" {
  count = local.private_mode ? 1 : 0

  description = "COA private front door VPC endpoints: 443 from the front door ALB only"
  vpc_id      = awscc_ec2_vpc.main.id
  tags        = { Name = "${local.front_door_path}/EndpointSG" }
}

resource "aws_vpc_security_group_ingress_rule" "front_door_alb" {
  for_each = local.private_mode ? toset([for c in var.ingress_cidrs : trimspace(c)]) : toset([])

  security_group_id = aws_security_group.front_door_alb[0].id
  description       = "HTTPS from ${each.value}"
  cidr_ipv4         = strcontains(each.value, ":") ? null : each.value
  cidr_ipv6         = strcontains(each.value, ":") ? each.value : null
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_egress_rule" "front_door_alb_to_endpoints" {
  count = local.private_mode ? 1 : 0

  security_group_id            = aws_security_group.front_door_alb[0].id
  description                  = "HTTPS to the front door VPC endpoints"
  referenced_security_group_id = aws_security_group.front_door_endpoint[0].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}

# The AgentCore endpoint keeps its own group, reached through the VPC.
resource "aws_vpc_security_group_egress_rule" "front_door_alb_to_vpc" {
  count = local.private_mode ? 1 : 0

  security_group_id = aws_security_group.front_door_alb[0].id
  description       = "HTTPS to the AgentCore VPC endpoint"
  cidr_ipv4         = awscc_ec2_vpc.main.cidr_block
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_ingress_rule" "front_door_endpoint_from_alb" {
  count = local.private_mode ? 1 : 0

  security_group_id            = aws_security_group.front_door_endpoint[0].id
  description                  = "HTTPS from the front door ALB"
  referenced_security_group_id = aws_security_group.front_door_alb[0].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}

resource "awscc_ec2_vpc_endpoint" "front_door" {
  for_each = local.front_door_endpoints

  vpc_endpoint_type   = "Interface"
  service_name        = "com.amazonaws.${var.aws_region}.${each.value}"
  vpc_id              = awscc_ec2_vpc.main.id
  private_dns_enabled = false
  security_group_ids  = [aws_security_group.front_door_endpoint[0].id]
  subnet_ids          = aws_subnet.private[*].id
  tags                = local.awscc_vpc_tags
}

locals {
  front_door_vpce = local.private_mode ? {
    "execute-api"       = awscc_ec2_vpc_endpoint.front_door["ExecuteApi"]
    "s3"                = awscc_ec2_vpc_endpoint.front_door["S3InterfaceEndpoint"]
    "bedrock-agentcore" = awscc_ec2_vpc_endpoint.interface["BedrockAgentCore"]
  } : {}
}

# Endpoint IDs, as the CDK publishes them (<ssm_prefix>/<env>/network/vpce/<service>).
resource "aws_ssm_parameter" "front_door_vpce" {
  for_each = local.front_door_vpce

  name        = "/${var.resource_prefix}/${var.env}/network/vpce/${each.key}"
  description = "Private front door ${each.key} VPC endpoint ID (#1769)"
  type        = "String"
  value       = each.value.id
}

# Terraform-only, for the web root (the CDK passes these as CloudFormation exports): the ALB
# security group, and each endpoint's ENI IDs, whose IPs become the ALB's targets.
resource "aws_ssm_parameter" "front_door_export" {
  for_each = local.private_mode ? merge(
    { "front-door-alb-security-group-id" = aws_security_group.front_door_alb[0].id },
    { for k, ep in local.front_door_vpce : "vpce/${k}/eni-ids" => join(",", ep.network_interface_ids) },
  ) : {}

  name        = "/${var.resource_prefix}/${var.env}/network/${each.key}"
  description = "Private front door export for other Terraform roots (#1769)"
  type        = "String"
  value       = each.value
}

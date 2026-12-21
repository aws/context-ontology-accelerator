# VPC endpoints. Keys are the CDK construct ids without the "Endpoint" suffix, because CDK
# writes the construct path into each endpoint security group's description.

locals {
  # Gateway endpoints (free; keep S3/DynamoDB traffic off the NAT gateway).
  gateway_endpoints = {
    S3       = "s3"
    DynamoDb = "dynamodb"
  }

  # Interface endpoints, private DNS on, in the private subnets.
  interface_endpoints = {
    BedrockRuntime   = "bedrock-runtime"
    BedrockAgentCore = "bedrock-agentcore"
    CloudWatchLogs   = "logs"
    EcrApi           = "ecr.api"
    EcrDkr           = "ecr.dkr"
    Ssm              = "ssm"
    SecretsManager   = "secretsmanager"
    Aoss             = "aoss-data" # OpenSearch Serverless data plane
    Sts              = "sts"
    EventBridge      = "events"
    Sqs              = "sqs"
    StepFunctions    = "states"
    Athena           = "athena"
    Glue             = "glue"
    Lambda           = "lambda"
    Ecs              = "ecs"
    DataZone         = "datazone"
    NeptuneGraph     = "neptune-graph"
    NeptuneGraphData = "neptune-graph-data"
    AossControlPlane = "aoss" # OpenSearch Serverless control plane
  }
}

resource "awscc_ec2_vpc_endpoint" "gateway" {
  for_each = local.gateway_endpoints

  vpc_endpoint_type = "Gateway"
  service_name      = "com.amazonaws.${var.aws_region}.${each.value}"
  vpc_id            = awscc_ec2_vpc.main.id
  route_table_ids   = concat(awscc_ec2_route_table.private[*].id, awscc_ec2_route_table.public[*].id)
  tags              = local.awscc_vpc_tags
}

# The group CDK creates for each interface endpoint: HTTPS from the VPC CIDR.
resource "aws_security_group" "endpoint" {
  for_each = local.interface_endpoints

  description = "${local.stack_name}/Vpc/${each.key}Endpoint/SecurityGroup"
  vpc_id      = awscc_ec2_vpc.main.id
  tags        = { Name = local.vpc_name }

  ingress {
    description = "from ${awscc_ec2_vpc.main.cidr_block}:443"
    cidr_blocks = [awscc_ec2_vpc.main.cidr_block]
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
  }

  egress {
    description = "Allow all outbound traffic by default"
    cidr_blocks = ["0.0.0.0/0"]
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
  }
}

resource "awscc_ec2_vpc_endpoint" "interface" {
  for_each = local.interface_endpoints

  vpc_endpoint_type   = "Interface"
  service_name        = "com.amazonaws.${var.aws_region}.${each.value}"
  vpc_id              = awscc_ec2_vpc.main.id
  private_dns_enabled = true
  security_group_ids  = [aws_security_group.endpoint[each.key].id]
  subnet_ids          = aws_subnet.private[*].id
  tags                = local.awscc_vpc_tags
}

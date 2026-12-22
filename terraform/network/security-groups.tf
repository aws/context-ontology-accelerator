# Workload security groups. Every group here is a cross-stack export, and other stacks' code
# requests rules on them, so no group has inline rules: each rule, CIDR or group peer, is a
# separate awscc_ec2_security_group_ingress/_egress resource. An inline block would make the
# aws provider revoke the separate rules on the next apply.

locals {
  source_db_ports = [5432, 3306, 1433, 5439, 1521]

  # connector_egress_cidrs narrows the connector's internet-bound egress; empty means anywhere.
  # distinct(): a repeated CIDR is one rule, as in the CDK, not a duplicate for_each key.
  connector_egress_peers = length(var.connector_egress_cidrs) > 0 ? distinct(var.connector_egress_cidrs) : ["0.0.0.0/0"]
  connector_egress_scope = length(var.connector_egress_cidrs) > 0 ? join(",", var.connector_egress_cidrs) : "anywhere"

  # What CDK writes into a group with allowAllOutbound: false and no egress rule, so the
  # group gets no default allow-all rule.
  cdk_no_egress = {
    description = "Disallow all traffic"
    cidr        = "255.255.255.255/32"
    protocol    = "icmp"
    from_port   = 252
    to_port     = 86
  }

  # Keyed by port, and the peering's JDBC rules by "<port> <CIDR>" (jdbc.tf).
  lambda_egress = merge(
    local.jdbc_egress,
    {
      "443" = {
        description = "HTTPS to AWS APIs (interface endpoints + S3/DDB gateway prefix lists)"
        cidr        = "0.0.0.0/0"
        protocol    = "tcp"
        from_port   = 443
        to_port     = 443
      }
    },
    # The discovery Lambda connects directly to source databases.
    { for port in local.source_db_ports : tostring(port) => {
      description = "Source database ${port} (direct JDBC discovery)"
      cidr        = "0.0.0.0/0"
      protocol    = "tcp"
      from_port   = port
      to_port     = port
    } },
  )

  # Keyed by peer CIDR, or "none" for the CDK no-egress rule.
  discovery_ocsp_egress = var.connector_ocsp_egress ? { for cidr in local.connector_egress_peers : cidr => {
    description = "Snowflake OCSP for direct discovery to ${local.connector_egress_scope}"
    cidr        = cidr
    protocol    = "tcp"
    from_port   = 80
    to_port     = 80
  } } : { none = local.cdk_no_egress }

  # Keyed "sparql" or "sparql <peer CIDR>". The peer CIDRs get their rule with or without
  # jdbc_peer_vpc_id, as in the CDK.
  sparql_source_egress = merge({
    sparql = {
      description = "RDF_SPARQL source endpoint in the VPC (graph-verify reachability probe)"
      cidr        = awscc_ec2_vpc.main.cidr_block
      protocol    = "tcp"
      from_port   = 8182
      to_port     = 8182
    }
    }, { for cidr in local.jdbc_peer_cidrs : "sparql ${cidr}" => {
      description = "RDF_SPARQL source endpoint in peer network ${cidr} (graph-verify reachability probe)"
      cidr        = cidr
      protocol    = "tcp"
      from_port   = 8182
      to_port     = 8182
  } })

  # Keyed "<port> <peer CIDR>". The peering's JDBC rules (jdbc.tf) come first, so an equal rule
  # below replaces one, as the CDK keeps the connector's own rule.
  connector_egress = merge(
    local.jdbc_egress,
    merge([for cidr in local.connector_egress_peers : { for port in local.source_db_ports : "${port} ${cidr}" => {
      description = "Source database ${port}"
      cidr        = cidr
      protocol    = "tcp"
      from_port   = port
      to_port     = port
    } }]...),
    var.connector_ocsp_egress ? { for cidr in local.connector_egress_peers : "80 ${cidr}" => {
      description = "Snowflake OCSP for managed connector to ${local.connector_egress_scope}"
      cidr        = cidr
      protocol    = "tcp"
      from_port   = 80
      to_port     = 80
    } } : {},
    { for cidr in local.connector_egress_peers : "443 ${cidr}" => {
      description = "HTTPS: Snowflake wire protocol + AWS APIs (Glue/S3/STS)"
      cidr        = cidr
      protocol    = "tcp"
      from_port   = 443
      to_port     = 443
    } },
  )

  # The CIDR egress rules with static keys, keyed "<group>/<rule key>". discovery_ocsp and
  # connector are keyed by peer CIDR, so they keep their own resources (below), whose addresses
  # a moved block could not follow.
  cidr_egress_by_group = {
    neptune = { id = aws_security_group.neptune.id, rules = { none = local.cdk_no_egress } }
    aoss    = { id = aws_security_group.aoss.id, rules = { none = local.cdk_no_egress } }
    ecs = { id = aws_security_group.ecs.id, rules = { "443" = {
      description = "HTTPS to AWS APIs (interface endpoints + S3/DDB gateway prefix lists)"
      cidr        = "0.0.0.0/0"
      protocol    = "tcp"
      from_port   = 443
      to_port     = 443
    } } }
    authorizer = { id = aws_security_group.authorizer.id, rules = { all = {
      description = "Allow all outbound traffic by default"
      cidr        = "0.0.0.0/0"
      protocol    = "-1"
      from_port   = null
      to_port     = null
    } } }
    lambda               = { id = aws_security_group.lambda.id, rules = local.lambda_egress }
    sparql_source_egress = { id = aws_security_group.sparql_source_egress.id, rules = local.sparql_source_egress }
  }
  cidr_egress = merge([for group, g in local.cidr_egress_by_group : {
    for key, rule in g.rules : "${group}/${key}" => merge(rule, { group_id = g.id })
  }]...)
}

# Neptune never initiates connections: no egress. Ingress from ECS and Lambda below.
resource "aws_security_group" "neptune" {
  name        = "${local.name_prefix}-neptune-sg"
  description = "Neptune cluster security group"
  vpc_id      = awscc_ec2_vpc.main.id
}

resource "aws_security_group" "ecs" {
  name        = "${local.name_prefix}-ecs-sg"
  description = "ECS Fargate tasks security group"
  vpc_id      = awscc_ec2_vpc.main.id
}

resource "aws_security_group" "lambda" {
  name        = "${local.name_prefix}-lambda-sg"
  description = "Lambda functions security group"
  vpc_id      = awscc_ec2_vpc.main.id
}

# The API authorizer fetches the IdP's signing keys, which may be served on any port.
resource "aws_security_group" "authorizer" {
  name        = "${local.name_prefix}-authorizer-sg"
  description = "API authorizer security group"
  vpc_id      = awscc_ec2_vpc.main.id
}

# Attached only to the Snowflake discovery Lambda.
resource "aws_security_group" "discovery_ocsp" {
  name        = "${local.name_prefix}-discovery-ocsp-sg"
  description = "Snowflake discovery OCSP egress security group"
  vpc_id      = awscc_ec2_vpc.main.id
}

resource "aws_security_group" "sparql_source_egress" {
  name        = "${local.name_prefix}-sparql-source-egress-sg"
  description = "Graph source SPARQL endpoint egress security group"
  vpc_id      = awscc_ec2_vpc.main.id
}

# Not attached to the aoss-data endpoint (that one has its own group in endpoints.tf), so its
# ingress rules have no effect; see the aossSecurityGroup doc in network-stack.ts.
resource "aws_security_group" "aoss" {
  name        = "${local.name_prefix}-aoss-vpce-sg"
  description = "AOSS VPC endpoint - accept HTTPS from authorized components"
  vpc_id      = awscc_ec2_vpc.main.id
}

# Used by Glue Connections to reach source databases.
resource "aws_security_group" "connector" {
  name        = "${local.name_prefix}-connector-sg"
  description = "Glue Connection / Athena connector - outbound to source databases"
  vpc_id      = awscc_ec2_vpc.main.id
}

resource "awscc_ec2_security_group_egress" "cidr" {
  for_each = local.cidr_egress

  group_id    = each.value.group_id
  cidr_ip     = each.value.cidr
  description = each.value.description
  ip_protocol = each.value.protocol
  from_port   = each.value.from_port
  to_port     = each.value.to_port
}

resource "awscc_ec2_security_group_egress" "discovery_ocsp" {
  for_each = local.discovery_ocsp_egress

  group_id    = aws_security_group.discovery_ocsp.id
  cidr_ip     = each.value.cidr
  description = each.value.description
  ip_protocol = each.value.protocol
  from_port   = each.value.from_port
  to_port     = each.value.to_port
}

resource "awscc_ec2_security_group_egress" "connector" {
  for_each = local.connector_egress

  group_id    = aws_security_group.connector.id
  cidr_ip     = each.value.cidr
  description = each.value.description
  ip_protocol = each.value.protocol
  from_port   = each.value.from_port
  to_port     = each.value.to_port
}

resource "awscc_ec2_security_group_ingress" "neptune_from_ecs" {
  group_id                 = aws_security_group.neptune.id
  source_security_group_id = aws_security_group.ecs.id
  description              = "Allow Neptune Gremlin/SPARQL from ECS tasks"
  ip_protocol              = "tcp"
  from_port                = 8182
  to_port                  = 8182
}

resource "awscc_ec2_security_group_ingress" "neptune_from_lambda" {
  group_id                 = aws_security_group.neptune.id
  source_security_group_id = aws_security_group.lambda.id
  description              = "Allow Neptune Gremlin/SPARQL from Lambda functions"
  ip_protocol              = "tcp"
  from_port                = 8182
  to_port                  = 8182
}

# Requested by ontology-stack.ts (addIngressRule on the ECS group) but synthesized into the
# network stack's template, so this root owns it; an ontology root must not declare it again.
resource "awscc_ec2_security_group_ingress" "ecs_from_lambda" {
  group_id                 = aws_security_group.ecs.id
  source_security_group_id = aws_security_group.lambda.id
  description              = "Allow ontology-engine API from api-proxy Lambda"
  ip_protocol              = "tcp"
  from_port                = 8001
  to_port                  = 8001
}

resource "awscc_ec2_security_group_ingress" "aoss_from_ecs" {
  group_id                 = aws_security_group.aoss.id
  source_security_group_id = aws_security_group.ecs.id
  description              = "Allow HTTPS from ECS tasks"
  ip_protocol              = "tcp"
  from_port                = 443
  to_port                  = 443
}

# Requested by metric-service-stack.ts (addIngressRule on the AOSS group) but synthesized into
# the network stack's template, so this root owns it; a metric-service root must not declare it
# again.
resource "awscc_ec2_security_group_ingress" "aoss_from_lambda" {
  group_id                 = aws_security_group.aoss.id
  source_security_group_id = aws_security_group.lambda.id
  description              = "Allow HTTPS from metric Lambda to AOSS VPC endpoint"
  ip_protocol              = "tcp"
  from_port                = 443
  to_port                  = 443
}

# Glue managed connectors need self-referencing rules in both directions.
resource "awscc_ec2_security_group_ingress" "connector_self" {
  group_id                 = aws_security_group.connector.id
  source_security_group_id = aws_security_group.connector.id
  description              = "Glue connector self-reference (ingress)"
  ip_protocol              = "tcp"
  from_port                = 0
  to_port                  = 65535
}

resource "awscc_ec2_security_group_egress" "connector_self" {
  group_id                      = aws_security_group.connector.id
  destination_security_group_id = aws_security_group.connector.id
  description                   = "Glue connector self-reference (egress)"
  ip_protocol                   = "tcp"
  from_port                     = 0
  to_port                       = 65535
}

resource "awscc_ec2_security_group_egress" "ecs_to_neptune" {
  group_id                      = aws_security_group.ecs.id
  destination_security_group_id = aws_security_group.neptune.id
  description                   = "Neptune Gremlin/SPARQL"
  ip_protocol                   = "tcp"
  from_port                     = 8182
  to_port                       = 8182
}

resource "awscc_ec2_security_group_egress" "lambda_to_neptune" {
  group_id                      = aws_security_group.lambda.id
  destination_security_group_id = aws_security_group.neptune.id
  description                   = "Neptune Gremlin/SPARQL"
  ip_protocol                   = "tcp"
  from_port                     = 8182
  to_port                       = 8182
}

resource "awscc_ec2_security_group_egress" "lambda_to_ecs" {
  group_id                      = aws_security_group.lambda.id
  destination_security_group_id = aws_security_group.ecs.id
  description                   = "Ontology-engine API: api-proxy Lambda to ECS Cloud Map service"
  ip_protocol                   = "tcp"
  from_port                     = 8001
  to_port                       = 8001
}

# Cross-network JDBC connectivity, VPC-peering mode: JdbcConnectivity
# (infra/lib/constructs/jdbc-connectivity.ts), which network-stack.ts adds in the created-VPC
# mode when `jdbc_peer_vpc_id` is set. The peer side (accepting a cross-account request, the
# return routes, the database security group) is not part of the stack, as in the CDK.

locals {
  jdbc_peer_vpc_id = trimspace(var.jdbc_peer_vpc_id)
  # ctxList trims each CIDR. distinct(): a repeated CIDR is one SG rule in the CDK, and one route
  # here (the CDK would emit two routes to it, which CloudFormation rejects).
  jdbc_peer_cidrs = distinct([for c in var.jdbc_peer_cidrs : trimspace(c)])
  jdbc_peering    = local.jdbc_peer_vpc_id != ""

  # JdbcConnectivity's client-group egress, keyed "<port> <CIDR>" (the connector rules' key, so
  # a rule the connector already has wins, as CDK keeps the first of two equal rules).
  jdbc_ports = [5432, 3306, 1433, 5439]
  jdbc_egress = { for pair in setproduct(local.jdbc_ports, local.jdbc_peering ? local.jdbc_peer_cidrs : []) : "${pair[0]} ${pair[1]}" => {
    description = "JDBC ${pair[0]} to peer/TGW ${pair[1]}"
    cidr        = pair[1]
    protocol    = "tcp"
    from_port   = pair[0]
    to_port     = pair[0]
  } }
}

resource "awscc_ec2_vpc_peering_connection" "jdbc" {
  count = local.jdbc_peering ? 1 : 0

  vpc_id        = awscc_ec2_vpc.main.id
  peer_vpc_id   = local.jdbc_peer_vpc_id
  peer_owner_id = trimspace(var.jdbc_peer_owner_id) != "" ? trimspace(var.jdbc_peer_owner_id) : null
  peer_region   = trimspace(var.jdbc_peer_region) != "" ? trimspace(var.jdbc_peer_region) : null
  tags          = local.awscc_tags
}

# One route per private route table and peer CIDR (PeerRoute<i>_<j>), keyed "<i> <CIDR>".
resource "awscc_ec2_route" "jdbc_peer" {
  for_each = { for pair in setproduct(range(length(local.azs)), local.jdbc_peering ? local.jdbc_peer_cidrs : []) : "${pair[0]} ${pair[1]}" => pair }

  destination_cidr_block    = each.value[1]
  route_table_id            = awscc_ec2_route_table.private[each.value[0]].id
  vpc_peering_connection_id = awscc_ec2_vpc_peering_connection.jdbc[0].id
}

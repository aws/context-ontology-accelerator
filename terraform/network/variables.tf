variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`)."
  type        = string
}

variable "aws_region" {
  description = "Region the stack deploys to."
  type        = string
}

variable "project_tag" {
  description = "Value of the `Project` tag on every resource (CDK context `project_tag`)."
  type        = string
  default     = "semantic-context"
}

variable "vpc_cidr" {
  description = "CIDR of the VPC (CDK context `vpc_cidr`). Changing it replaces the VPC and everything in it."
  type        = string
  default     = "10.0.0.0/16"

  # parseIpv4Cidr and validateVpcCidr in network-stack.ts; the size check, which needs the AZ
  # count, is a precondition on the VPC.
  validation {
    condition     = can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", var.vpc_cidr)) && can(cidrhost(var.vpc_cidr, 0))
    error_message = "'${var.vpc_cidr}' is not an IPv4 CIDR (e.g. 10.40.0.0/16)."
  }
  validation {
    condition     = try(cidrsubnet(var.vpc_cidr, 0, 0) == var.vpc_cidr, true)
    error_message = "'${var.vpc_cidr}' has host bits set; use the network address of the block."
  }
  validation {
    condition     = try(tonumber(split("/", var.vpc_cidr)[1]) >= 16 && tonumber(split("/", var.vpc_cidr)[1]) <= 28, true)
    error_message = "vpc_cidr ${var.vpc_cidr}: AWS allows a VPC between /16 and /28."
  }
}

variable "availability_zones" {
  description = "Explicit override of the AZ names the VPC is pinned to. Empty resolves them as the CDK app does (see agentcore_az_ids)."
  type        = list(string)
  default     = []

  # The VPC needs two AZs, as resolveAgentCoreAzNames requires.
  validation {
    condition     = length(var.availability_zones) == 0 || (length(distinct(var.availability_zones)) == length(var.availability_zones) && length(var.availability_zones) >= 2)
    error_message = "availability_zones must be empty or list at least two distinct AZ names."
  }
}

variable "agentcore_az_ids" {
  description = "Per region, the zone IDs AgentCore supports; a region not listed supports every AZ."
  type        = map(list(string))
  # Mirrors AGENTCORE_RESTRICTED_AZ_IDS in infra/lib/utils/agentcore-az.ts; keep the two in step.
  default = {
    "us-east-1" = ["use1-az1", "use1-az2", "use1-az4"]
  }
}

variable "connector_egress_cidrs" {
  description = "Narrow the internet-bound egress of the connector and OCSP groups to these CIDRs (CDK context `connector_egress_cidrs`). Empty means 0.0.0.0/0."
  type        = list(string)
  default     = []

  # ec2.Peer.ipv4 in network-stack.ts; a repeated CIDR yields one rule, as in the CDK.
  validation {
    condition     = alltrue([for c in var.connector_egress_cidrs : can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", c)) && can(cidrhost(c, 0))])
    error_message = "connector_egress_cidrs: Invalid IPv4 CIDR: \"${join("\", \"", [for c in var.connector_egress_cidrs : c if !(can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", c)) && can(cidrhost(c, 0)))])}\"."
  }
  validation {
    condition     = alltrue([for c in var.connector_egress_cidrs : try(cidrsubnet(c, 0, 0) == c, true)])
    error_message = "connector_egress_cidrs: '${join("', '", [for c in var.connector_egress_cidrs : c if !try(cidrsubnet(c, 0, 0) == c, true)])}' has host bits set; use the network address of the block."
  }
}

variable "connector_ocsp_egress" {
  description = "Allow Snowflake OCSP (port 80) egress (CDK context `connector_ocsp_egress`, false only when set to \"false\")."
  type        = bool
  default     = true
}

# Cross-network JDBC connectivity, VPC-peering mode (JdbcConnectivity in
# infra/lib/constructs/jdbc-connectivity.ts). Empty keeps the root as without the context keys.

variable "jdbc_peer_vpc_id" {
  description = "VPC to peer with for JDBC sources (CDK context `jdbc_peer_vpc_id`). Empty: no peering."
  type        = string
  default     = ""

  # parsePeeringContext in network-stack.ts.
  validation {
    condition     = trimspace(var.jdbc_peer_vpc_id) == "" || length(var.jdbc_peer_cidrs) > 0
    error_message = "jdbc_peer_vpc_id requires jdbc_peer_cidrs."
  }
}

variable "jdbc_peer_cidrs" {
  description = "CIDRs in the peer network that host the databases (CDK context `jdbc_peer_cidrs`, comma-separated there). With jdbc_peer_vpc_id: routes and JDBC egress; SPARQL egress either way."
  type        = list(string)
  default     = []

  # ec2.Peer.ipv4 and validateVpcCidr in network-stack.ts.
  validation {
    condition     = alltrue([for c in var.jdbc_peer_cidrs : can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", trimspace(c))) && can(cidrhost(trimspace(c), 0))])
    error_message = "jdbc_peer_cidrs: Invalid IPv4 CIDR: \"${join("\", \"", [for c in var.jdbc_peer_cidrs : c if !(can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", trimspace(c))) && can(cidrhost(trimspace(c), 0)))])}\"."
  }
  validation {
    condition     = alltrue([for c in var.jdbc_peer_cidrs : try(cidrsubnet(trimspace(c), 0, 0) == trimspace(c), true)])
    error_message = "jdbc_peer_cidrs: '${join("', '", [for c in var.jdbc_peer_cidrs : c if !try(cidrsubnet(trimspace(c), 0, 0) == trimspace(c), true)])}' has host bits set; use the network address of the block."
  }
  # Compared at the shorter prefix of the two: equal there means one block contains the other.
  validation {
    condition = alltrue([for c in var.jdbc_peer_cidrs : try(
      cidrsubnet("${cidrhost(trimspace(c), 0)}/${min(tonumber(split("/", trimspace(c))[1]), tonumber(split("/", var.vpc_cidr)[1]))}", 0, 0)
      != cidrsubnet("${cidrhost(var.vpc_cidr, 0)}/${min(tonumber(split("/", trimspace(c))[1]), tonumber(split("/", var.vpc_cidr)[1]))}", 0, 0),
    true)])
    error_message = "vpc_cidr ${var.vpc_cidr} overlaps a peer network in jdbc_peer_cidrs; peering and its routes need disjoint ranges."
  }
}

variable "jdbc_peer_owner_id" {
  description = "Peer account id, for cross-account peering (CDK context `jdbc_peer_owner_id`). Empty: this account."
  type        = string
  default     = ""
}

variable "jdbc_peer_region" {
  description = "Peer region, for cross-region peering (CDK context `jdbc_peer_region`). Empty: this region."
  type        = string
  default     = ""
}

variable "deployment_mode" {
  description = "How COA is exposed (CDK context `deployment_mode`): public (CloudFront, public API) or private (internal ALB, private API, AgentCore through VPC endpoints; #1769)."
  type        = string
  default     = "public"

  validation {
    condition     = contains(["public", "private"], var.deployment_mode)
    error_message = "deployment_mode must be one of public, private."
  }
}

variable "ingress_cidrs" {
  description = "Private mode: CIDRs allowed to reach the internal ALB on 443 (CDK context `ingress_cidrs`, comma-separated there)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.ingress_cidrs : can(cidrhost(trimspace(c), 0)) && !endswith(trimspace(c), "/0")])
    error_message = "ingress_cidrs must be CIDRs and must not include any /0 range such as 0.0.0.0/0 or ::/0 (private mode has no public entry point)."
  }
  validation {
    condition     = var.deployment_mode != "private" || length(var.ingress_cidrs) > 0
    error_message = "Private mode requires ingress_cidrs: the networks that may reach the internal ALB."
  }
}

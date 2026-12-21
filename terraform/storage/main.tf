# Storage stack: the hand-maintained Terraform twin of
# infra/lib/stacks/foundation/storage-stack.ts (Neptune, OpenSearch Serverless vector store,
# Athena and ontology-artifacts buckets).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"
  is_prod     = var.env == "prod"
  account_id  = data.aws_caller_identity.current.account_id

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "foundation"
  }

  # awscc resources take tags as a list of {key, value}.
  awscc_tags = [for k, v in local.common_tags : { key = k, value = v }]

  # aossName() in infra/lib/context.ts: the prefixed name, or, past 32 characters, its first 25
  # characters without trailing dashes plus "-" and the first 6 hex digits of its SHA-256.
  aoss_full_names = { for n in ["vector-store", "encryption", "network", "vector-store-group"] : n => "${local.name_prefix}-${n}" }
  aoss_names = { for n, full in local.aoss_full_names : n => (length(full) <= 32 ? full
    : "${replace(substr(full, 0, 25), "/-+$/", "")}-${substr(sha256(full), 0, 6)}"
  ) }
  collection_name = local.aoss_names["vector-store"]

  # allowedOrigin in infra/bin/app.ts: the UI custom domain, else "*" outside prod.
  allowed_origin = var.ui_domain != "" ? "https://${var.ui_domain}" : "*"
}

data "aws_caller_identity" "current" {}

# What this stack imports from the network stack (published by ../network).

data "aws_ssm_parameter" "private_subnet_ids" {
  name = "/${var.resource_prefix}/${var.env}/network/private-subnet-ids"
}

data "aws_ssm_parameter" "neptune_security_group_id" {
  name = "/${var.resource_prefix}/${var.env}/network/neptune-security-group-id"
}

data "aws_ssm_parameter" "aoss_vpc_endpoint_id" {
  name = "/${var.resource_prefix}/${var.env}/network/aoss-vpc-endpoint-id"
}

# Neptune (IAM auth, encrypted, 7-day backups).

resource "awscc_neptune_db_subnet_group" "neptune" {
  db_subnet_group_name        = "${local.name_prefix}-neptune-subnet-group"
  db_subnet_group_description = "Private subnets for the SemanticContext Neptune cluster"
  subnet_ids                  = split(",", data.aws_ssm_parameter.private_subnet_ids.insecure_value)
  tags                        = local.awscc_tags
}

# applyRemovalPolicy(DESTROY): deleted with the stack and, like CloudFormation's DeletionPolicy
# Delete, without a final snapshot. Deletion protection is on in prod, as in the CDK.
resource "awscc_neptune_db_cluster" "neptune" {
  db_cluster_identifier   = "${local.name_prefix}-neptune"
  engine_version          = "1.4.7.0"
  db_subnet_group_name    = awscc_neptune_db_subnet_group.neptune.db_subnet_group_name
  vpc_security_group_ids  = [data.aws_ssm_parameter.neptune_security_group_id.insecure_value]
  iam_auth_enabled        = true
  storage_encrypted       = true
  deletion_protection     = local.is_prod
  backup_retention_period = 7
  tags                    = local.awscc_tags
}

resource "awscc_neptune_db_instance" "neptune_primary" {
  db_instance_identifier = "${local.name_prefix}-neptune-primary"
  db_instance_class      = var.neptune_instance_class
  db_cluster_identifier  = awscc_neptune_db_cluster.neptune.db_cluster_identifier
  tags                   = local.awscc_tags
}

# OpenSearch Serverless: NEXTGEN collection group and vector collection.

# aws_ rather than awscc_: the API returns the policy re-serialized, which awscc compares as a
# string (a whitespace diff on every plan); the aws provider compares the JSON semantically.
resource "aws_opensearchserverless_security_policy" "encryption" {
  name = local.aoss_names["encryption"]
  type = "encryption"
  policy = jsonencode({
    Rules       = [{ ResourceType = "collection", Resource = ["collection/${local.collection_name}"] }]
    AWSOwnedKey = true
  })
}

# VPC-only on every stage: only the deployment's aoss-data endpoint reaches the collection.
resource "aws_opensearchserverless_security_policy" "network" {
  name = local.aoss_names["network"]
  type = "network"
  policy = jsonencode([{
    Rules = [
      { ResourceType = "collection", Resource = ["collection/${local.collection_name}"] },
      { ResourceType = "dashboard", Resource = ["collection/${local.collection_name}"] },
    ]
    SourceVPCEs = [data.aws_ssm_parameter.aoss_vpc_endpoint_id.insecure_value]
  }])
}

resource "aws_opensearchserverless_collection_group" "vector_store" {
  name             = local.aoss_names["vector-store-group"]
  description      = "Group for SemanticContext vector store for embeddings and similarity search"
  generation       = "NEXTGEN"
  standby_replicas = "ENABLED"
  capacity_limits = [{
    max_indexing_capacity_in_ocu = var.aoss_max_ocu
    max_search_capacity_in_ocu   = var.aoss_max_ocu
    min_indexing_capacity_in_ocu = var.aoss_min_ocu
    min_search_capacity_in_ocu   = var.aoss_min_ocu
  }]
}

# The synth-time warning of storage-stack.ts for aoss_min_ocu = 0.
check "aoss_min_ocu_nonzero" {
  assert {
    condition     = var.aoss_min_ocu != 0
    error_message = "AOSS min OCU is 0: indexing capacity can scale to zero, so under load the NEXTGEN circuit breaker sheds bulk writes with HTTP 429. Use a non-zero floor (e.g. 2) for ingest-heavy environments."
  }
}

resource "awscc_opensearchserverless_collection" "vector_store" {
  name                  = local.collection_name
  collection_group_name = aws_opensearchserverless_collection_group.vector_store.name
  type                  = "VECTORSEARCH"
  description           = "SemanticContext vector store for embeddings and similarity search"
  tags                  = local.awscc_tags

  depends_on = [
    aws_opensearchserverless_security_policy.encryption,
    aws_opensearchserverless_security_policy.network,
  ]
}

# AuthNZ stack: the hand-maintained Terraform twin of
# infra/lib/stacks/foundation/authnz-stack.ts.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "authnz"
  }
}

# Tables (DynamoDBTable in infra/lib/constructs/dynamodb-table.ts).
# On-demand, AWS-managed encryption, point-in-time recovery.
# prevent_destroy: the CDK retains the tables in prod (terraform/README.md, retained data).

resource "aws_dynamodb_table" "roles" {
  name             = "${local.name_prefix}-roles"
  billing_mode     = "PAY_PER_REQUEST"
  hash_key         = "PK"
  range_key        = "SK"
  stream_enabled   = true
  stream_view_type = "NEW_AND_OLD_IMAGES"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
  server_side_encryption {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_table" "resource_role_mappings" {
  name             = "${local.name_prefix}-resource-role-mappings"
  billing_mode     = "PAY_PER_REQUEST"
  hash_key         = "PK"
  range_key        = "SK"
  stream_enabled   = true
  stream_view_type = "NEW_AND_OLD_IMAGES"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }
  attribute {
    name = "principalKey"
    type = "S"
  }
  attribute {
    name = "resourceRoleKey"
    type = "S"
  }
  attribute {
    name = "namespaceKey"
    type = "S"
  }
  attribute {
    name = "principalRoleKey"
    type = "S"
  }

  # The authorizer resolves a caller's grants from the JWT group claims through this index.
  global_secondary_index {
    name            = "PrincipalIndex"
    projection_type = "ALL"
    key_schema {
      attribute_name = "principalKey"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "resourceRoleKey"
      key_type       = "RANGE"
    }
  }
  global_secondary_index {
    name            = "NamespaceGrantsIndex"
    projection_type = "ALL"
    key_schema {
      attribute_name = "namespaceKey"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "principalRoleKey"
      key_type       = "RANGE"
    }
  }

  point_in_time_recovery {
    enabled = true
  }
  server_side_encryption {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_table" "cache_invalidation" {
  name         = "${local.name_prefix}-cache-invalidation"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
  server_side_encryption {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

# clientToken records of retry-safe create operations; they expire after 24 h through the TTL.
resource "aws_dynamodb_table" "idempotency" {
  name         = "${local.name_prefix}-idempotency"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"

  attribute {
    name = "PK"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }
  server_side_encryption {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

# The namespace, sources, metric and ontology stacks read the idempotency table from here
# (IDEMPOTENCY_TABLE_SSM_SUFFIX in infra/lib/utils/idempotency.ts).
resource "aws_ssm_parameter" "idempotency_table_name" {
  name        = "${local.ssm_prefix}/authnz/idempotency-table-name"
  description = "Idempotency-record DynamoDB table name"
  type        = "String"
  value       = aws_dynamodb_table.idempotency.name
}

# Terraform-only: published for other Terraform roots; CDK passes this as a CloudFormation export.
# The api, mcp, namespace and serve stacks import these table names and ARNs.
locals {
  published_tables = {
    "roles-table-name"                        = aws_dynamodb_table.roles.name
    "roles-table-arn"                         = aws_dynamodb_table.roles.arn
    "roles-table-stream-arn"                  = aws_dynamodb_table.roles.stream_arn
    "resource-role-mappings-table-name"       = aws_dynamodb_table.resource_role_mappings.name
    "resource-role-mappings-table-arn"        = aws_dynamodb_table.resource_role_mappings.arn
    "resource-role-mappings-table-stream-arn" = aws_dynamodb_table.resource_role_mappings.stream_arn
    "cache-invalidation-table-name"           = aws_dynamodb_table.cache_invalidation.name
    "cache-invalidation-table-arn"            = aws_dynamodb_table.cache_invalidation.arn
  }
}

resource "aws_ssm_parameter" "published" {
  for_each = local.published_tables

  name  = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
  type  = "String"
  value = each.value
}

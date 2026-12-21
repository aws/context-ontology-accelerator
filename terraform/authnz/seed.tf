# Seed items. CDK writes each with an AwsCustomResource (DynamoDB putItem), which brings a
# singleton SDK-call Lambda, its role and one IAM policy per item; aws_dynamodb_table_item
# replaces all of that. Unlike the custom resources, which have no onDelete, destroying an item
# here deletes it from the table.
#
# CDK stamps createdAt/updatedAt/grantedAt with the synth time, so every deploy rewrites them.
# Here each item's time_static is replaced when the item's content changes, so the timestamps
# record the last change and a plan with no content change is empty.

locals {
  # seedBuiltInRoles in authnz-stack.ts. The policies are read from the same files
  # (Paths.authorizationSeed in infra/lib/paths.ts).
  seed_dir = "${path.module}/../../libs/common/src/coa_authorization/seed"
  built_in_roles = {
    "platform-admin" = {
      name        = "Platform Admin"
      scope       = "GLOBAL"
      description = "Full access to all resources across all namespaces"
      file        = "global_admin.cedar"
    }
    "platform-viewer" = {
      name        = "Platform Viewer"
      scope       = "GLOBAL"
      description = "Read-only access across all namespaces"
      file        = "global_viewer.cedar"
    }
    "namespace-owner" = {
      name        = "Namespace Owner"
      scope       = "NAMESPACE"
      description = "Full control within a namespace"
      file        = "namespace_owner.cedar"
    }
    "data-steward" = {
      name        = "Data Steward"
      scope       = "NAMESPACE"
      description = "Manage data sources, ontologies, metrics, and documents within a namespace"
      file        = "namespace_data_steward.cedar"
    }
    "data-analyst" = {
      name        = "Data Analyst"
      scope       = "NAMESPACE"
      description = "Query and read access within a namespace"
      file        = "namespace_data_analyst.cedar"
    }
    "namespace-maintainer" = {
      name        = "Namespace Maintainer"
      scope       = "NAMESPACE"
      description = "Full control within a namespace"
      file        = "namespace_maintainer.cedar"
    }
    "default" = {
      name        = "Default"
      scope       = "GLOBAL"
      description = "Default policy applied to all authenticated users"
      file        = "default.cedar"
    }
  }

  role_items = { for id, r in local.built_in_roles : id => {
    PK          = { S = r.scope == "GLOBAL" ? "GLOBAL" : "NAMESPACE_TEMPLATE" }
    SK          = { S = "ROLE#${id}" }
    name        = { S = r.name }
    description = { S = r.description }
    isBuiltIn   = { BOOL = true }
    cedarPolicy = { S = file("${local.seed_dir}/${r.file}") }
    scope       = { S = r.scope }
  } }

  # The claimsMappings loop in authnz-stack.ts, keyed like its construct ids
  # (SeedGroupMapping-<group>-<role>). The key attributes carry the group through
  # sanitizePrincipalKey (libs/ts-shared/src/authnz.ts): lower-cased and trimmed when it holds
  # an "@", then percent-encoded except A-Z a-z 0-9 - _ . ~ and "@" (urlencode writes a space
  # as "+", encodeURIComponent as "%20").
  group_mappings = merge([for m in var.claims_mappings : {
    for role in m.mapped_roles : "${m.group_value}-${role}" => {
      group = m.group_value
      role  = role
      key = replace(replace(urlencode(
        strcontains(m.group_value, "@") ? lower(trimspace(m.group_value)) : m.group_value
      ), "+", "%20"), "%40", "@")
    }
  }]...)

  group_mapping_items = { for k, g in local.group_mappings : k => {
    PK               = { S = "Platform::GLOBAL#Group::${g.key}" }
    SK               = { S = "ROLE#${g.role}" }
    resourceType     = { S = "Platform" }
    resourceId       = { S = "GLOBAL" }
    principalType    = { S = "Group" }
    principalId      = { S = g.group }
    role             = { S = g.role }
    principalKey     = { S = "Group::${g.key}" }
    resourceRoleKey  = { S = "Platform::GLOBAL#ROLE#${g.role}" }
    namespaceKey     = { S = "NS#GLOBAL" }
    principalRoleKey = { S = "Group::${g.key}#ROLE#${g.role}" }
    grantedBy        = { S = "system" }
  } }
}

resource "time_static" "role_seeded" {
  for_each = local.role_items

  triggers = { item = sha256(jsonencode(each.value)) }
}

resource "aws_dynamodb_table_item" "role" {
  for_each = local.role_items

  table_name = aws_dynamodb_table.roles.name
  hash_key   = aws_dynamodb_table.roles.hash_key
  range_key  = aws_dynamodb_table.roles.range_key
  item = jsonencode(merge(each.value, {
    createdAt = { S = time_static.role_seeded[each.key].rfc3339 }
    updatedAt = { S = time_static.role_seeded[each.key].rfc3339 }
  }))
}

resource "time_static" "group_mapping_seeded" {
  for_each = local.group_mapping_items

  triggers = { item = sha256(jsonencode(each.value)) }
}

resource "aws_dynamodb_table_item" "group_mapping" {
  for_each = local.group_mapping_items

  table_name = aws_dynamodb_table.resource_role_mappings.name
  hash_key   = aws_dynamodb_table.resource_role_mappings.hash_key
  range_key  = aws_dynamodb_table.resource_role_mappings.range_key
  item = jsonencode(merge(each.value, {
    grantedAt = { S = time_static.group_mapping_seeded[each.key].rfc3339 }
  }))
}

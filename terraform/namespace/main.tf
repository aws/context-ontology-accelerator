# Namespace stack: the hand-maintained Terraform twin of
# infra/lib/stacks/services/namespace-stack.ts (the namespaces table, the SMUS DataZone domain with
# its system project, form type and asset type, the SMUS roles) and its NamespaceDeletionPipeline
# construct (functions.tf). Apply it after network, storage, authnz, vkg and eni-warm.
#
# The functions' code is built by the CDK: run `node terraform/scripts/build-lambda-assets.mjs
# namespace` before `plan` (see ../README.md).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-namespace"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "namespace"
  }

  # awscc resources take tags as a list of {key, value}.
  awscc_tags = [for k, v in local.common_tags : { key = k, value = v }]

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  # allowedOrigin in infra/bin/app.ts: the UI custom domain, else "*" outside prod.
  allowed_origin = var.ui_domain != "" ? "https://${var.ui_domain}" : "*"

  # ontologyEngineEndpoint as infra/bin/app.ts builds it.
  ontology_engine_endpoint = "http://ontology-engine.${local.name_prefix}-services.local:8001"

  private_subnet_ids    = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  lambda_security_group = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value
  roles_table_name      = data.aws_ssm_parameter.authnz["roles-table-name"].insecure_value
  roles_table_arn       = data.aws_ssm_parameter.authnz["roles-table-arn"].insecure_value
  rrm_table_name        = data.aws_ssm_parameter.authnz["resource-role-mappings-table-name"].insecure_value
  rrm_table_arn         = data.aws_ssm_parameter.authnz["resource-role-mappings-table-arn"].insecure_value
  idempotency_table     = data.aws_ssm_parameter.cdk["authnz/idempotency-table-name"].insecure_value
  vkg_cluster_arn       = data.aws_ssm_parameter.vkg_cluster_arn.insecure_value
  ontology_bucket_name  = data.aws_ssm_parameter.ontology_bucket_name.insecure_value

  datazone_domains = "arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/*"
  domain_id        = awscc_datazone_domain.smus.domain_id
  root_domain_unit = awscc_datazone_domain.smus.root_domain_unit_id

  lambda_assume_role = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network, authnz, storage and vkg stacks (published by those
# roots), and the SSM parameters the CDK reads at their CDK names (valueForStringParameter; the
# explicit addDependency on storage and authnz in infra/bin/app.ts).

data "aws_ssm_parameter" "network" {
  for_each = toset(["private-subnet-ids", "lambda-security-group-id", "service-namespace-id"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "authnz" {
  for_each = toset(["roles-table-name", "roles-table-arn", "resource-role-mappings-table-name", "resource-role-mappings-table-arn"])
  name     = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
}

data "aws_ssm_parameter" "ontology_bucket_name" {
  name = "/${var.resource_prefix}/${var.env}/storage/ontology-artifacts-bucket-name"
}

data "aws_ssm_parameter" "vkg_cluster_arn" {
  name = "/${var.resource_prefix}/${var.env}/vkg/cluster-arn"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset(["authnz/idempotency-table-name", "opensearch/endpoint", "opensearch/collection-name"])
  name     = "${local.ssm_prefix}/${each.key}"
}

# Namespaces table (DynamoDBTable in infra/lib/constructs/dynamodb-table.ts). CDK retains it when
# env is "prod" and deletes it otherwise; prevent_destroy cannot depend on env, so it is set in
# every environment (see terraform/README.md for a non-prod teardown).
resource "aws_dynamodb_table" "namespaces" {
  name         = "${local.name_prefix}-namespaces"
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
  attribute {
    name = "name"
    type = "S"
  }

  global_secondary_index {
    name            = "NameByIndex"
    hash_key        = "name"
    projection_type = "ALL"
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

# SMUS domain execution role and its scoped managed policy (SMUSExecutionPolicy). The policy
# names the role by its name, not its ARN attribute: the role attaches the policy.

resource "aws_iam_policy" "smus_execution" {
  name        = "${local.name_prefix}-smus-exec-policy"
  description = "Scoped permissions for SMUS domain execution role"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "DataZoneDomainRead", Action = "datazone:GetDomain", Effect = "Allow", Resource = local.datazone_domains },
      {
        Sid      = "DataZoneProjectEnvironment"
        Action   = ["datazone:CreateProject", "datazone:GetProject", "datazone:UpdateProject", "datazone:CreateEnvironment", "datazone:GetEnvironment", "datazone:UpdateEnvironment"]
        Effect   = "Allow"
        Resource = local.datazone_domains
      },
      {
        Action = [
          "sagemaker:CreateDomain", "sagemaker:DescribeDomain", "sagemaker:UpdateDomain", "sagemaker:DeleteDomain",
          "sagemaker:CreateUserProfile", "sagemaker:DescribeUserProfile", "sagemaker:UpdateUserProfile", "sagemaker:DeleteUserProfile",
          "sagemaker:CreateSpace", "sagemaker:DescribeSpace", "sagemaker:UpdateSpace", "sagemaker:DeleteSpace",
        ]
        Effect   = "Allow"
        Resource = [for t in ["domain", "user-profile", "space"] : "arn:aws:sagemaker:${var.aws_region}:${local.account_id}:${t}/*"]
      },
      {
        Action = [
          "glue:CreateDatabase", "glue:GetDatabase", "glue:UpdateDatabase", "glue:DeleteDatabase",
          "glue:CreateTable", "glue:GetTable", "glue:UpdateTable", "glue:DeleteTable", "glue:GetTables",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:table/*",
        ]
      },
      {
        Sid      = "LakeFormationPermissions"
        Action   = ["lakeformation:GrantPermissions", "lakeformation:RevokePermissions", "lakeformation:GetDataAccess", "lakeformation:ListPermissions"]
        Effect   = "Allow"
        Resource = "*"
      },
      {
        Action   = ["athena:StartQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults", "athena:StopQueryExecution"]
        Effect   = "Allow"
        Resource = "arn:aws:athena:${var.aws_region}:${local.account_id}:workgroup/*"
      },
      {
        Action   = ["redshift:DescribeClusters", "redshift:GetClusterCredentials"]
        Effect   = "Allow"
        Resource = "arn:aws:redshift:${var.aws_region}:${local.account_id}:cluster:*"
      },
      {
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"]
        Effect   = "Allow"
        Resource = ["arn:aws:s3:::${local.name_prefix}-*", "arn:aws:s3:::${local.name_prefix}-*/*"]
      },
      {
        Sid      = "IAMReadPlatformRoles"
        Action   = ["iam:GetRole", "iam:ListRolePolicies", "iam:GetRolePolicy"]
        Effect   = "Allow"
        Resource = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-*"
      },
      {
        Sid    = "IAMPassSelfToSMUSServices"
        Action = "iam:PassRole"
        Condition = { StringEquals = { "iam:PassedToService" = [
          "datazone.amazonaws.com", "sagemaker.amazonaws.com", "glue.amazonaws.com", "lakeformation.amazonaws.com", "athena.amazonaws.com",
        ] } }
        Effect   = "Allow"
        Resource = "arn:aws:iam::${local.account_id}:role/${local.name_prefix}-smus-exec"
      },
      {
        Action   = ["scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule"]
        Effect   = "Allow"
        Resource = "arn:aws:scheduler:${var.aws_region}:${local.account_id}:schedule/*"
      },
      {
        Action = [
          "bedrock:CreateAgent", "bedrock:GetAgent", "bedrock:UpdateAgent", "bedrock:DeleteAgent", "bedrock:InvokeAgent",
          "bedrock:CreateKnowledgeBase", "bedrock:GetKnowledgeBase", "bedrock:UpdateKnowledgeBase", "bedrock:DeleteKnowledgeBase",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:bedrock:${var.aws_region}:${local.account_id}:agent/*",
          "arn:aws:bedrock:${var.aws_region}:${local.account_id}:knowledge-base/*",
        ]
      },
      {
        Action = [
          "emr-serverless:CreateApplication", "emr-serverless:GetApplication", "emr-serverless:UpdateApplication", "emr-serverless:DeleteApplication",
          "emr-serverless:StartJobRun", "emr-serverless:GetJobRun", "emr-serverless:CancelJobRun",
        ]
        Effect   = "Allow"
        Resource = "arn:aws:emr-serverless:${var.aws_region}:${local.account_id}:/applications/*"
      },
      {
        Action   = ["airflow:GetEnvironment", "airflow:CreateEnvironment", "airflow:UpdateEnvironment", "airflow:DeleteEnvironment"]
        Effect   = "Allow"
        Resource = "arn:aws:airflow:${var.aws_region}:${local.account_id}:environment/*"
      },
    ]
  })
}

resource "aws_iam_role" "domain_execution" {
  name = "${local.name_prefix}-smus-exec"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "datazone.amazonaws.com" } },
      # The SMUS service principals, scoped to this account.
      {
        Action    = ["sts:AssumeRole", "sts:TagSession", "sts:SetContext", "sts:SetSourceIdentity"]
        Condition = { StringEquals = { "aws:SourceAccount" = local.account_id } }
        Effect    = "Allow"
        Principal = { Service = [
          "datazone.amazonaws.com", "sagemaker.amazonaws.com", "glue.amazonaws.com", "bedrock.amazonaws.com", "scheduler.amazonaws.com",
          "lakeformation.amazonaws.com", "airflow-serverless.amazonaws.com", "athena.amazonaws.com", "redshift.amazonaws.com", "emr-serverless.amazonaws.com",
        ] }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "domain_execution" {
  role       = aws_iam_role.domain_execution.name
  policy_arn = aws_iam_policy.smus_execution.arn
}

# DataZone. awscc throughout: these are the CloudFormation types the CDK uses, and the aws provider
# lacks the project profile, project membership and owner resources and the project's
# projectProfileId. Every one is RemovalPolicy.RETAIN in the CDK (DataZone refuses the plain
# deletes: a domain with projects, an enabled form type), so each has prevent_destroy here; the
# domain is torn down out of band as scripts/destroy.sh does (see terraform/README.md).

# DataZone assumes the new execution role on CreateDomain and fails with 403 while IAM has not
# propagated it yet (CloudFormation's slower pace hides this in the CDK).
resource "time_sleep" "domain_execution_role" {
  create_duration = "30s"
  triggers        = { role = aws_iam_role.domain_execution.arn }

  depends_on = [aws_iam_role_policy_attachment.domain_execution]
}

resource "awscc_datazone_domain" "smus" {
  name                  = "${local.name_prefix}-smus-catalog"
  description           = "SMUS domain for namespace isolation and metadata management"
  domain_execution_role = aws_iam_role.domain_execution.arn
  service_role          = aws_iam_role.domain_execution.arn
  domain_version        = "V2"
  tags                  = local.awscc_tags

  # domain.node.addDependency(executionRole): the role with its policy.
  depends_on = [time_sleep.domain_execution_role]

  lifecycle {
    prevent_destroy = true
  }
}

resource "awscc_datazone_project_profile" "default" {
  domain_identifier = local.domain_id
  name              = "${local.name_prefix}-default"
  description       = "Default metadata-only project profile"
  status            = "ENABLED"

  lifecycle {
    prevent_destroy = true
  }
}

# CREATE_FORM_TYPE and CREATE_ASSET_TYPE for project owners on the root domain unit.
resource "awscc_datazone_policy_grant" "create_type" {
  for_each = {
    CREATE_FORM_TYPE  = { create_form_type = { include_child_domain_units = true } }
    CREATE_ASSET_TYPE = { create_asset_type = { include_child_domain_units = true } }
  }

  domain_identifier = local.domain_id
  entity_type       = "DOMAIN_UNIT"
  entity_identifier = local.root_domain_unit
  policy_type       = each.key
  detail            = each.value
  principal = {
    project = {
      project_designation = "OWNER"
      project_grant_filter = {
        domain_unit_filter = { domain_unit = local.root_domain_unit, include_child_domain_units = true }
      }
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "awscc_datazone_project" "system" {
  domain_identifier  = local.domain_id
  name               = "${local.name_prefix}-system"
  description        = "System project owning shared form and asset types"
  project_profile_id = awscc_datazone_project_profile.default.project_profile_id

  lifecycle {
    prevent_destroy = true
  }
}

resource "awscc_datazone_form_type" "coa_table_metadata" {
  domain_identifier         = local.domain_id
  name                      = "CoaTableMetadata"
  owning_project_identifier = awscc_datazone_project.system.project_id
  description               = "Enriched table metadata: technical metadata, business metadata, PKs, FKs, columns"
  status                    = "ENABLED"
  model = {
    # generatedFields: JSON list of the table fields COA generated in full (see namespace-stack.ts).
    smithy = chomp(<<-EOT
      structure CoaTableMetadata {
          @amazon.datazone#searchable
          tableName: smithy.api#String
          @amazon.datazone#searchable
          databaseName: smithy.api#String
          @amazon.datazone#searchable
          dataSourceId: smithy.api#String
          @amazon.datazone#searchable
          namespaceId: smithy.api#String
          databaseDescription: smithy.api#String
          @amazon.datazone#searchable
          description: smithy.api#String
          columnCount: smithy.api#Integer
          partitionKeys: smithy.api#String
          format: smithy.api#String
          location: smithy.api#String
          @amazon.datazone#searchable
          synonyms: smithy.api#String
          @amazon.datazone#searchable
          glossaryTerms: smithy.api#String
          tags: smithy.api#String
          enrichmentSource: smithy.api#String
          reviewStatus: smithy.api#String
          generatedFields: smithy.api#String
          primaryKeyColumns: smithy.api#String
          primaryKeySource: smithy.api#String
          primaryKeyConfidence: smithy.api#Float
          foreignKeys: smithy.api#String
          columns: smithy.api#String
      }
    EOT
    )
  }

  depends_on = [awscc_datazone_policy_grant.create_type["CREATE_FORM_TYPE"]]

  lifecycle {
    prevent_destroy = true
  }
}

# The shared project access role (DzProjectAccessRole) and its domain user profile.

resource "aws_iam_role" "dz_project_access" {
  name        = "${local.name_prefix}-dz-project-access"
  description = "Shared role for DataZone project access - assumed by service Lambdas"
  # withSessionTags(): callers whose sessions carry transitive tags can assume it.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Effect    = "Allow"
      Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
    }]
  })
}

resource "aws_iam_role_policy" "dz_project_access" {
  name = "DataZoneAccess"
  role = aws_iam_role.dz_project_access.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = [
        "datazone:CreateAsset", "datazone:CreateAssetRevision", "datazone:CreateFormType", "datazone:DeleteAsset",
        "datazone:DeleteProject", "datazone:GetAsset", "datazone:GetFormType", "datazone:GetProject",
        "datazone:ListAssets", "datazone:Search", "datazone:SearchListings",
      ]
      Effect = "Allow"
      Resource = [
        "arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/${local.domain_id}",
        "arn:aws:datazone:${var.aws_region}:${local.account_id}:domain/${local.domain_id}/*",
      ]
    }]
  })
}

resource "awscc_datazone_user_profile" "dz_project_access" {
  domain_identifier = local.domain_id
  user_identifier   = aws_iam_role.dz_project_access.arn
  user_type         = "IAM_ROLE"
  status            = "ACTIVATED"

  depends_on = [aws_iam_role_policy.dz_project_access]

  lifecycle {
    prevent_destroy = true
  }
}

# The namespace API function's role as a domain user and owner of the root domain unit
# (LambdaUserProfile, LambdaDomainOwner). The role is in functions.tf.

resource "awscc_datazone_user_profile" "namespace_api" {
  domain_identifier = local.domain_id
  user_identifier   = aws_iam_role.namespace_api.arn
  user_type         = "IAM_ROLE"

  depends_on = [aws_lambda_function.namespace_api]

  lifecycle {
    prevent_destroy = true
  }
}

resource "awscc_datazone_owner" "namespace_api" {
  domain_identifier = local.domain_id
  entity_type       = "DOMAIN_UNIT"
  entity_identifier = local.root_domain_unit
  owner             = { user = { user_identifier = aws_iam_role.namespace_api.arn } }

  depends_on = [awscc_datazone_user_profile.namespace_api]

  lifecycle {
    prevent_destroy = true
  }
}

# The CoaRelationalTable asset type. DataZone has no CloudFormation type for it, so the CDK backs a
# custom resource (cr.Provider + cdk.CustomResource) with the AssetTypeCrFn handler
# (infra/lib/lambdas/asset-type-handler.ts). aws_datazone_asset_type is not used: it replaces the
# asset type on a form-type revision change (DeleteAssetType, which fails for a type in use), where
# the handler's Update records a new revision in place and verifies the pin. So the app's function
# is kept, invoked by aws_lambda_invocation instead of the provider framework function (dropped).

resource "aws_iam_role" "asset_type_cr" {
  name_prefix        = substr("${local.stack_name}-AssetTypeCrFnServiceRole", 0, 38)
  assume_role_policy = local.lambda_assume_role
}

resource "aws_iam_role_policy_attachment" "asset_type_cr" {
  role       = aws_iam_role.asset_type_cr.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "asset_type_cr" {
  name = "AssetTypeCrFnServiceRoleDefaultPolicy47A7ED39"
  role = aws_iam_role.asset_type_cr.id
  policy = jsonencode({
    Version = "2012-10-17"
    # GetAssetType lets an Update verify the pinned form-type revision.
    Statement = [{ Action = ["datazone:CreateAssetType", "datazone:GetAssetType", "datazone:DeleteAssetType"], Effect = "Allow", Resource = "*" }]
  })
}

# NodejsFunction: esbuild-bundled by the CDK (build-lambda-assets.mjs).
resource "aws_lambda_function" "asset_type_cr" {
  function_name    = "${local.name_prefix}-asset-type-cr"
  role             = aws_iam_role.asset_type_cr.arn
  runtime          = "nodejs24.x"
  handler          = "index.handler"
  filename         = "${local.zip_dir}/AssetTypeCrFn.zip"
  source_code_hash = lookup(local.zip_hash, "AssetTypeCrFn", null)
  timeout          = 30

  environment {
    variables = local.brand_env
  }

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "AssetTypeCrFn")
      error_message = local.zip_missing
    }
  }

  depends_on = [aws_iam_role_policy_attachment.asset_type_cr, aws_iam_role_policy.asset_type_cr]
}

# The handler calls DataZone as its role: a domain user, owner of the system project and of the root
# domain unit (AssetTypeCrUserProfile, AssetTypeCrMembership, AssetTypeCrDomainOwner).

resource "awscc_datazone_user_profile" "asset_type_cr" {
  domain_identifier = local.domain_id
  user_identifier   = aws_iam_role.asset_type_cr.arn
  user_type         = "IAM_ROLE"

  depends_on = [aws_lambda_function.asset_type_cr]

  lifecycle {
    prevent_destroy = true
  }
}

resource "awscc_datazone_project_membership" "asset_type_cr" {
  domain_identifier  = local.domain_id
  project_identifier = awscc_datazone_project.system.project_id
  member             = { user_identifier = aws_iam_role.asset_type_cr.arn }
  designation        = "PROJECT_OWNER"

  depends_on = [awscc_datazone_user_profile.asset_type_cr]

  lifecycle {
    prevent_destroy = true
  }
}

resource "awscc_datazone_owner" "asset_type_cr" {
  domain_identifier = local.domain_id
  entity_type       = "DOMAIN_UNIT"
  entity_identifier = local.root_domain_unit
  owner             = { user = { user_identifier = aws_iam_role.asset_type_cr.arn } }

  depends_on = [awscc_datazone_user_profile.asset_type_cr]

  lifecycle {
    prevent_destroy = true
  }
}

# The handler switches on the CloudFormation RequestType, which lifecycle_scope CRUD cannot set (it
# adds a `tf` key), so this sends the event the provider framework sends on an Update, once per
# change of the properties (CREATE_ONLY reinvokes on replacement). Update is create-or-update: it
# creates a missing asset type, keeps a correctly pinned one, and otherwise records a new revision
# pinning the current form revision, failing the apply if the pin does not take. The handler's
# best-effort Delete is not sent: the domain it lives in is retained and deleted out of band.
resource "aws_lambda_invocation" "coa_relational_table" {
  function_name = aws_lambda_function.asset_type_cr.function_name
  input = jsonencode({
    RequestType        = "Update"
    LogicalResourceId  = "CoaRelationalTable"
    PhysicalResourceId = "${local.domain_id}/CoaRelationalTable"
    ResourceProperties = {
      DomainId     = local.domain_id
      ProjectId    = awscc_datazone_project.system.project_id
      Name         = "CoaRelationalTable"
      Description  = "Relational table asset (Glue or JDBC source)"
      FormName     = "CoaTableMetadata"
      FormRevision = awscc_datazone_form_type.coa_table_metadata.revision
    }
  })

  depends_on = [
    awscc_datazone_policy_grant.create_type["CREATE_ASSET_TYPE"],
    awscc_datazone_project_membership.asset_type_cr,
    awscc_datazone_owner.asset_type_cr,
  ]
}

# Admin login role (DomainLoginRole): assumed via the console to reach the SMUS UI. It trusts only
# the given admin principals, by default the account's Admin role (never the account root).

locals {
  admin_principal_arns = coalescelist(
    [for a in var.smus_admin_principal_arns : trimspace(a) if trimspace(a) != ""],
    ["arn:aws:iam::${local.account_id}:role/Admin"],
  )
}

resource "aws_iam_role" "login" {
  name = "${local.name_prefix}-smus-login"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { AWS = local.admin_principal_arns } }],
      var.smus_require_mfa ? [{
        Sid       = "DenyAssumeWithoutMFA"
        Action    = "sts:AssumeRole"
        Condition = { BoolIfExists = { "aws:MultiFactorAuthPresent" = "false" } }
        Effect    = "Deny"
        Principal = { AWS = "*" }
      }] : [],
    )
  })
}

resource "aws_iam_role_policy_attachment" "login" {
  role       = aws_iam_role.login.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/SageMakerStudioAdminIAMConsolePolicy"
}

resource "aws_iam_role_policy" "login" {
  name = "PassExecutionRole"
  role = aws_iam_role.login.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "IAMPassRoleStatement"
      Action    = "iam:PassRole"
      Condition = { StringEquals = { "iam:PassedToService" = "datazone.amazonaws.com" } }
      Effect    = "Allow"
      Resource  = aws_iam_role.domain_execution.arn
    }]
  })
}

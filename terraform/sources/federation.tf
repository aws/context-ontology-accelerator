# Database federation: the Glue / Lake Formation role of the managed federated catalogs, the
# federation provisioner (the scan state machine's federation step, which creates them), its
# registration as a Lake Formation data-lake admin, and the Athena discovery workgroup.

# Discovery and enum sampling (SHOW/DESCRIBE/SELECT DISTINCT); results go to the spill bucket.
resource "aws_athena_workgroup" "discovery" {
  name          = "${local.name_prefix}-sources-discovery"
  description   = "Metadata discovery and enum sampling for COA data sources (SHOW/DESCRIBE/SELECT DISTINCT)"
  force_destroy = true

  configuration {
    enforce_workgroup_configuration    = false
    publish_cloudwatch_metrics_enabled = true

    result_configuration {
      output_location = "s3://${local.athena_spill_bucket}/discovery/"

      # For a caller that passes no result configuration: SSE-S3, the spill bucket's own default.
      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}

# Set as ROLE_ARN on each federated Glue connection; Lake Formation vends credentials with it for
# the managed (no-Lambda) connector.
resource "aws_iam_role" "federated_catalog" {
  name = "${local.name_prefix}-federated-catalog-role"
  assume_role_policy = jsonencode({
    Statement = [
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { Service = "glue.amazonaws.com" }
      },
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { Service = "lakeformation.amazonaws.com" }
      },
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.federation_provisioner.arn }
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_iam_role_policy" "federated_catalog" {
  name = "FederatedCatalogRoleDefaultPolicy635B1F68"
  role = aws_iam_role.federated_catalog.id
  policy = jsonencode({
    Statement = [
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [local.athena_spill_bucket_arn, "${local.athena_spill_bucket_arn}/*"]
      },
      {
        Action = "glue:GetConnection"
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:connection/${local.fed_resource_prefix}*",
        ]
      },
      {
        Action   = "glue:ManagedConnector"
        Effect   = "Allow"
        Resource = "*"
        Sid      = "GlueManagedConnectorExecution"
      },
      {
        Action = "secretsmanager:GetSecretValue"
        Condition = {
          StringEquals = { "aws:ResourceAccount" = local.account_id }
          Null         = { "secretsmanager:ResourceTag/${local.ns_tag_key}" = "false" }
        }
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:*:secret:*"
        Sid      = "ReadCredentialSecretInAccount"
      },
      {
        Action = "secretsmanager:GetSecretValue"
        Condition = {
          StringNotEquals = { "aws:ResourceAccount" = local.account_id }
          Null            = { "aws:ResourceAccount" = "false" }
        }
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:*:secret:*"
        Sid      = "ReadCredentialSecretCrossAccount"
      },
      {
        Action    = "kms:Decrypt"
        Condition = { StringLike = { "kms:ViaService" = "secretsmanager.*.amazonaws.com" } }
        Effect    = "Allow"
        Resource  = "*"
        Sid       = "DecryptCredentialSecret"
      },
      {
        Action = [
          "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSubnets",
          "ec2:DescribeSecurityGroups",
          "ec2:DescribeVpcs",
          "ec2:DescribeRouteTables",
          "ec2:DescribeAvailabilityZones",
        ]
        Effect   = "Allow"
        Resource = "*"
        Sid      = "Ec2NetworkDescribe"
      },
      {
        Action   = ["ec2:CreateNetworkInterface", "ec2:DeleteNetworkInterface", "ec2:CreateTags"]
        Effect   = "Allow"
        Resource = "*"
        Sid      = "Ec2NetworkInterfaceManagement"
      },
      {
        Action    = "ec2:CreateNetworkInterfacePermission"
        Condition = { StringEquals = { "ec2:AuthorizedService" = "glue.amazonaws.com" } }
        Effect    = "Allow"
        Resource  = "arn:aws:ec2:${var.aws_region}:${local.account_id}:network-interface/*"
        Sid       = "Ec2CreateNetworkInterfacePermissionForGlue"
      },
    ]
    Version = "2012-10-17"
  })
}

# The connector and the sources API assume it to grant Lake Formation permissions (it is the
# data-lake admin).
resource "aws_iam_role" "federation_provisioner" {
  name_prefix = substr("${local.stack_name}-FederationProvisionerFnServiceRole", 0, 38)
  assume_role_policy = jsonencode({
    Statement = [
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { Service = "lambda.amazonaws.com" }
      },
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.db_connector.arn }
      },
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.sources_api.arn }
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_iam_role_policy" "federation_provisioner" {
  name = "FederationProvisionerFnServiceRoleDefaultPolicy1842E553"
  role = aws_iam_role.federation_provisioner.id
  policy = jsonencode({
    Statement = [
      { Action = local.ddb_read_write, Effect = "Allow", Resource = local.sources_table_arns },
      {
        Action   = local.ddb_stream
        Effect   = "Allow"
        Resource = local.sources_table_arns
      },
      {
        Action   = local.s3_read_write
        Effect   = "Allow"
        Resource = [local.athena_spill_bucket_arn, "${local.athena_spill_bucket_arn}/*"]
      },
      {
        Action   = "sts:AssumeRole"
        Effect   = "Allow"
        Resource = aws_iam_role.federated_catalog.arn
      },
      {
        # Federation re-checks a custom connector's binding tag before marking the source queryable.
        Action   = "lambda:ListTags"
        Effect   = "Allow"
        Resource = "arn:aws:lambda:${var.aws_region}:*:function:*"
        Sid      = "CustomConnectorBindingTagRead"
      },
      {
        Action = [
          "glue:CreateConnection",
          "glue:DeleteConnection",
          "glue:GetConnection",
          "glue:UpdateConnection",
          "glue:PassConnection",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:connection/${local.fed_resource_prefix}*",
        ]
        Sid = "GlueConnectionManagement"
      },
      {
        Action = ["glue:CreateCatalog", "glue:DeleteCatalog", "glue:GetCatalog", "glue:GetDatabase"]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog/${local.fed_resource_prefix}*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/${local.fed_resource_prefix}*/*",
        ]
        Sid = "GlueFederatedCatalogManagement"
      },
      {
        Action = ["glue:GetDatabase", "glue:GetDatabases", "glue:GetTable", "glue:GetTables"]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog/${local.fed_resource_prefix}*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/${local.fed_resource_prefix}*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:table/${local.fed_resource_prefix}*",
        ]
        Sid = "GlueFederatedCatalogRead"
      },
      {
        Action = [
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetTags",
        ]
        Effect = "Allow"
        Resource = [
          "arn:aws:glue:${var.aws_region}:${local.account_id}:catalog",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:database/*",
          "arn:aws:glue:${var.aws_region}:${local.account_id}:table/*/*",
        ]
        Sid = "GlueNativeDatabaseRead"
      },
      {
        Action = [
          "lakeformation:RegisterResource",
          "lakeformation:DeregisterResource",
          "lakeformation:DescribeResource",
          "lakeformation:GrantPermissions",
          "lakeformation:RevokePermissions",
        ]
        Effect   = "Allow"
        Resource = "*"
        Sid      = "LakeFormationFederation"
      },
      {
        Action   = "ssm:GetParameter"
        Effect   = "Allow"
        Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
        Sid      = "ReadConsumerQueryRoleParam"
      },
      {
        Action = ["secretsmanager:GetResourcePolicy", "secretsmanager:PutResourcePolicy"]
        Condition = {
          StringEquals = { "aws:ResourceAccount" = local.account_id }
          Null         = { "secretsmanager:ResourceTag/${local.ns_tag_key}" = "false" }
        }
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:*:secret:*"
        Sid      = "SecretResourcePolicyForConsumer"
      },
      {
        Action   = "secretsmanager:DescribeSecret"
        Effect   = "Allow"
        Resource = "arn:aws:secretsmanager:*:${local.account_id}:secret:*"
        Sid      = "DescribeSecretForNamespaceBinding"
      },
      {
        Action = "iam:PassRole"
        Condition = {
          StringEquals = { "iam:PassedToService" = ["glue.amazonaws.com", "lakeformation.amazonaws.com"] }
        }
        Effect   = "Allow"
        Resource = aws_iam_role.federated_catalog.arn
        Sid      = "PassFederatedCatalogRole"
      },
      {
        Action   = "iam:GetRole"
        Effect   = "Allow"
        Resource = aws_iam_role.federated_catalog.arn
        Sid      = "GetFederatedCatalogRole"
      },
    ]
    Version = "2012-10-17"
  })
}

resource "aws_lambda_function" "federation_provisioner" {
  function_name    = "${local.name_prefix}-sources-federation-provisioner"
  role             = aws_iam_role.federation_provisioner.arn
  runtime          = "python3.12"
  handler          = "coa_sources.database.pipeline.federation_handler.handler"
  architectures    = ["arm64"]
  filename         = "${local.zip_dir}/FederationProvisionerFn.zip"
  source_code_hash = lookup(local.zip_hash, "FederationProvisionerFn", null)
  timeout          = 300
  memory_size      = 512

  lifecycle {
    precondition {
      condition     = contains(keys(local.zip_hash), "FederationProvisionerFn")
      error_message = local.zip_missing
    }
  }

  vpc_config {
    subnet_ids         = local.private_subnet_ids
    security_group_ids = [local.lambda_security_group]
  }

  environment {
    variables = merge({
      SOURCES_TABLE                 = aws_dynamodb_table.sources.name
      CONNECTOR_SECURITY_GROUP_ID   = local.connector_security_group
      CONNECTOR_SUBNET_ID           = local.private_subnet_ids[0]
      RESOURCE_PREFIX               = "${local.name_prefix}-"
      ATHENA_SPILL_BUCKET           = local.athena_spill_bucket
      FEDERATED_CATALOG_ROLE_ARN    = aws_iam_role.federated_catalog.arn
      CONSUMER_QUERY_ROLE_SSM_PARAM = "${local.ssm_prefix}/${var.env}/serve/runtime-role-arn"
      RESOURCE_TAG_PREFIX           = var.resource_prefix
    }, local.brand_env)
  }

  depends_on = [aws_iam_role_policy.federation_provisioner, aws_iam_role_policy_attachment.lambda]
}

# Registers the provisioner role as a Lake Formation data-lake admin (LakeFormationAdmin in
# infra/lib/constructs/lakeformation-admin.ts).

resource "aws_iam_role" "lf_admin" {
  name_prefix        = substr("${local.stack_name}-FederationProvisionerLfAdminOnEventServiceRole", 0, 38)
  assume_role_policy = local.service_trust["lambda"]
}

resource "aws_iam_role_policy" "lf_admin" {
  name = "FederationProvisionerLfAdminOnEventServiceRoleDefaultPolicy9B014270"
  role = aws_iam_role.lf_admin.id
  policy = jsonencode({
    Statement = [
      {
        Action   = ["lakeformation:GetDataLakeSettings", "lakeformation:PutDataLakeSettings"]
        Effect   = "Allow"
        Resource = "*"
      },
      {
        Action   = "ssm:GetParameter"
        Effect   = "Allow"
        Resource = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${local.ssm_prefix}/sources/federation-provisioner-role-arn"
      },
    ]
    Version = "2012-10-17"
  })
}

# Code.fromAsset("lambdas/lakeformation-admin"): a plain directory, zipped as is.
data "archive_file" "lf_admin" {
  type        = "zip"
  source_dir  = "${path.module}/../../infra/lib/lambdas/lakeformation-admin"
  output_path = "${path.module}/build/lakeformation-admin.zip"
}

# CloudFormation generates this function's name; Terraform requires one.
resource "aws_lambda_function" "lf_admin" {
  function_name    = "${local.name_prefix}-sources-lf-admin"
  role             = aws_iam_role.lf_admin.arn
  runtime          = "python3.12"
  handler          = "index.handler"
  filename         = data.archive_file.lf_admin.output_path
  source_code_hash = data.archive_file.lf_admin.output_base64sha256
  timeout          = 120

  environment {
    variables = local.brand_env
  }

  depends_on = [aws_iam_role_policy.lf_admin, aws_iam_role_policy_attachment.lambda, aws_ssm_parameter.cdk["sources/federation-provisioner-role-arn"]]
}

# The LakeFormationAdmin custom resource. Its handler is kept because it appends the role to
# DataLakeAdmins without dropping the admins and settings already there, where
# aws_lakeformation_data_lake_settings owns and overwrites the whole list. aws_lambda_invocation
# replaces the provider framework and its function (dropped): it sends the Create event the
# framework sends, once per role ARN (RoleArn is in the properties so that a new role registers),
# and fails the apply if the handler fails. The handler reads the ARN from the SSM parameter.
resource "aws_lambda_invocation" "lf_admin" {
  function_name = aws_lambda_function.lf_admin.function_name
  input = jsonencode({
    RequestType       = "Create"
    LogicalResourceId = "FederationProvisionerLfAdmin"
    ResourceProperties = {
      RoleArnSsmParameterName = aws_ssm_parameter.cdk["sources/federation-provisioner-role-arn"].name
      RoleArn                 = aws_iam_role.federation_provisioner.arn
    }
  })
}

# The custom resource's Delete: deregisters the role this registration added, named by the
# physical id lf-admin-<role ARN> the handler returns, before the function and its role go. Run
# with the AWS CLI on the apply host, best effort as the handler's Delete is.
resource "terraform_data" "lf_admin_delete" {
  input = {
    function_name = aws_lambda_function.lf_admin.function_name
    region        = var.aws_region
    payload = jsonencode({
      RequestType        = "Delete"
      LogicalResourceId  = "FederationProvisionerLfAdmin"
      PhysicalResourceId = "lf-admin-${aws_iam_role.federation_provisioner.arn}"
      ResourceProperties = {
        RoleArnSsmParameterName = aws_ssm_parameter.cdk["sources/federation-provisioner-role-arn"].name
        RoleArn                 = aws_iam_role.federation_provisioner.arn
      }
    })
  }

  provisioner "local-exec" {
    when    = destroy
    command = "aws lambda invoke --region \"$REGION\" --function-name \"$FUNCTION\" --cli-binary-format raw-in-base64-out --payload \"$PAYLOAD\" /dev/null || true"
    environment = {
      REGION   = self.input.region
      FUNCTION = self.input.function_name
      PAYLOAD  = self.input.payload
    }
  }

  depends_on = [aws_iam_role_policy.lf_admin, aws_iam_role_policy_attachment.lambda]
}

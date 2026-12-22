# Sources stack: the hand-maintained Terraform twin of infra/lib/stacks/services/sources-stack.ts,
# the unified source registry: its two tables and data bucket (this file), the queues
# (queues.tf), the functions (functions.tf), the database federation (federation.tf), the
# enrichment and KG build tasks (ecs.tf), the four state machines (pipelines.tf), the alarms,
# metric filters and dashboards (monitoring.tf), the graph-source verify pipeline (graph.tf), the
# SSM parameters (parameters.tf) and the deny_bedrock policy (deny-bedrock.tf). Apply it after
# network, storage, authnz, namespace, guardrail (unless deny_bedrock) and eni-warm.
#
# The bundled functions' code is built by the CDK: run `node terraform/scripts/build-lambda-assets.mjs
# sources` before `plan` (see ../README.md). The three container images are pre-built.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-sources"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  url_suffix   = data.aws_partition.current.dns_suffix
  is_prod      = var.env == "prod"
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix
  guardrails   = !var.deny_bedrock

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  # namespaceTagKey in infra/lib/context.ts: the tag binding a credential secret to its namespaces.
  ns_tag_key = "${var.resource_prefix}:namespace"

  # Federated connections and catalogs are named {prefix}{env}ds_{hash}, the prefix lowercased
  # with every non-alphanumeric removed, as the provisioner's build_catalog_name builds it.
  fed_resource_prefix = "${replace(lower("${local.name_prefix}-"), "/[^a-z0-9]/", "")}ds_"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "sources"
  }

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function and container.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  # allowedOrigin in infra/bin/app.ts: the UI custom domain, else "*" outside prod.
  allowed_origin = var.ui_domain != "" ? "https://${var.ui_domain}" : "*"

  # bedrockModelArn in infra/lib/utils/bedrock-utils.ts: three or more dot-separated parts make an
  # inference profile.
  chat_model_arn = (length(split(".", var.bedrock_chat_model_id)) >= 3
    ? "arn:aws:bedrock:${var.aws_region}:${local.account_id}:inference-profile/${var.bedrock_chat_model_id}"
    : "arn:aws:bedrock:${var.aws_region}::foundation-model/${var.bedrock_chat_model_id}"
  )

  # bedrockInvokeModelResources in infra/lib/utils/bedrock-utils.ts: a profile and the foundation
  # model it routes to in every region; a bare id names the foundation model in this region.
  vision_model_is_profile = length(split(".", var.bedrock_vision_model_id)) >= 3
  vision_model_invoke_arns = (local.vision_model_is_profile
    ? [
      "arn:aws:bedrock:${var.aws_region}:${local.account_id}:inference-profile/${var.bedrock_vision_model_id}",
      "arn:aws:bedrock:*::foundation-model/${join(".", slice(split(".", var.bedrock_vision_model_id), 1, length(split(".", var.bedrock_vision_model_id))))}",
    ]
    : ["arn:aws:bedrock:${var.aws_region}::foundation-model/${var.bedrock_vision_model_id}"]
  )

  # guardrailProfileResources in infra/lib/context.ts.
  guardrail_profile_arns = trimspace(var.guardrail_profile) == "" ? [] : ["arn:aws:bedrock:*:${local.account_id}:guardrail-profile/${trimspace(var.guardrail_profile)}"]

  # ContainerImage.fromEcrRepository / DockerImageCode.fromEcr: the repository's account and region,
  # tagged with the part of the image URI after its last ":" ("latest" if empty).
  ecr_arn_parts = split(":", var.ecr_repository_arn)
  ecr_image = { for k, uri in {
    db_enrichment = var.sources_db_enrichment_image_uri
    kg_build      = var.sources_kg_build_image_uri
    preprocessing = var.sources_preprocessing_image_uri
    } : k => "${local.ecr_arn_parts[4]}.dkr.ecr.${local.ecr_arn_parts[3]}.${local.url_suffix}/${var.ecr_repository_name}:${coalesce(reverse(split(":", uri))[0], "latest")}"
  }

  private_subnet_ids                  = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  lambda_security_group               = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value
  discovery_ocsp_security_group       = data.aws_ssm_parameter.network["discovery-ocsp-security-group-id"].insecure_value
  connector_security_group            = data.aws_ssm_parameter.network["connector-security-group-id"].insecure_value
  ecs_security_group                  = data.aws_ssm_parameter.network["ecs-security-group-id"].insecure_value
  sparql_source_egress_security_group = data.aws_ssm_parameter.network["sparql-source-egress-security-group-id"].insecure_value

  neptune_endpoint            = data.aws_ssm_parameter.storage["neptune-cluster-endpoint"].insecure_value
  neptune_cluster_resource_id = data.aws_ssm_parameter.storage["neptune-cluster-resource-id"].insecure_value
  athena_results_bucket_arn   = data.aws_ssm_parameter.storage["athena-results-bucket-arn"].insecure_value
  athena_spill_bucket_arn     = data.aws_ssm_parameter.storage["athena-spill-bucket-arn"].insecure_value
  ontology_bucket_arn         = data.aws_ssm_parameter.storage["ontology-artifacts-bucket-arn"].insecure_value
  athena_spill_bucket         = data.aws_ssm_parameter.cdk["query/athena-spill-bucket"].insecure_value

  opensearch_endpoint        = data.aws_ssm_parameter.cdk["opensearch/endpoint"].insecure_value
  opensearch_collection_arn  = data.aws_ssm_parameter.cdk["opensearch/collection-arn"].insecure_value
  opensearch_collection_name = data.aws_ssm_parameter.cdk["opensearch/collection-name"].insecure_value
  domain_id                  = data.aws_ssm_parameter.cdk["smus/domain-id"].insecure_value
  project_access_role_arn    = data.aws_ssm_parameter.cdk["smus/dz-project-access-role-arn"].insecure_value
  namespaces_table_name      = data.aws_ssm_parameter.cdk["namespace/namespaces-table-name"].insecure_value
  idempotency_table          = data.aws_ssm_parameter.cdk["authnz/idempotency-table-name"].insecure_value
  guardrail_id               = local.guardrails ? data.aws_ssm_parameter.guardrail["retrieval-guardrail-id"].insecure_value : null
  guardrail_version          = local.guardrails ? data.aws_ssm_parameter.guardrail["retrieval-guardrail-version"].insecure_value : null

  # The namespaces table is imported by name (Table.fromTableName), so its grants name the ARN.
  namespaces_table_arn = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table/${local.namespaces_table_name}"
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network and storage stacks (published by those roots), and the
# SSM parameters the CDK reads at their CDK names (valueForStringParameter; the addDependency on
# namespace, storage, guardrail and authnz in infra/bin/app.ts).

data "aws_ssm_parameter" "network" {
  for_each = toset([
    "private-subnet-ids",
    "lambda-security-group-id",
    "discovery-ocsp-security-group-id",
    "connector-security-group-id",
    "ecs-security-group-id",
    "sparql-source-egress-security-group-id",
  ])
  name = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "storage" {
  for_each = toset([
    "neptune-cluster-endpoint",
    "neptune-cluster-resource-id",
    "athena-results-bucket-arn",
    "athena-spill-bucket-arn",
    "ontology-artifacts-bucket-arn",
  ])
  name = "/${var.resource_prefix}/${var.env}/storage/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset([
    "query/athena-spill-bucket",
    "opensearch/endpoint",
    "opensearch/collection-arn",
    "opensearch/collection-name",
    "smus/domain-id",
    "smus/dz-project-access-role-arn",
    "namespace/namespaces-table-name",
    "authnz/idempotency-table-name",
  ])
  name = "${local.ssm_prefix}/${each.key}"
}

# bedrockGuardrails false (deny_bedrock) reads no guardrail parameter: the guardrail stack is absent.
data "aws_ssm_parameter" "guardrail" {
  for_each = local.guardrails ? toset(["retrieval-guardrail-id", "retrieval-guardrail-version"]) : toset([])
  name     = "${local.ssm_prefix}/bedrock/${each.key}"
}

# Tables (DynamoDBTable in infra/lib/constructs/dynamodb-table.ts). The CDK retains them when env is
# "prod" and deletes them otherwise; prevent_destroy cannot depend on env, so it is set in every
# environment (see terraform/README.md for a non-prod teardown).

# PK = NS#{namespaceId}, SK = SRC#{sourceId}.
resource "aws_dynamodb_table" "sources" {
  name         = "${local.name_prefix}-sources"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  dynamic "attribute" {
    for_each = ["PK", "SK", "namespaceId", "createdAt", "sourceTypeCreatedAt", "name"]
    content {
      name = attribute.value
      type = "S"
    }
  }

  global_secondary_index {
    name            = "ByNamespace"
    hash_key        = "namespaceId"
    range_key       = "createdAt"
    projection_type = "ALL"
  }
  global_secondary_index {
    name            = "BySourceType"
    hash_key        = "namespaceId"
    range_key       = "sourceTypeCreatedAt"
    projection_type = "ALL"
  }
  global_secondary_index {
    name            = "ByName"
    hash_key        = "namespaceId"
    range_key       = "name"
    projection_type = "KEYS_ONLY"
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

resource "aws_dynamodb_table" "source_scan_jobs" {
  name         = "${local.name_prefix}-source-scan-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  dynamic "attribute" {
    for_each = ["PK", "SK", "namespaceId"]
    content {
      name = attribute.value
      type = "S"
    }
  }

  global_secondary_index {
    name            = "ByNamespace"
    hash_key        = "namespaceId"
    projection_type = "ALL"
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

# Buckets: SSE-S3, public access blocked, TLS-only bucket policy (enforceSSL).
#
# removalPolicy DESTROY + autoDeleteObjects outside prod: force_destroy replaces CDK's
# autoDeleteObjects custom resource (Custom::S3AutoDeleteObjects, its provider Lambda and role,
# the bucket-policy statement granting that role, and the aws-cdk:auto-delete-objects tag).
# prevent_destroy: the CDK retains both buckets in prod.

# Access-logs bucket (AccessLogsBucket in infra/lib/constructs/access-logs-bucket.ts).
resource "aws_s3_bucket" "access_logs" {
  bucket        = "${local.name_prefix}-sources-logs-${local.account_id}"
  force_destroy = !local.is_prod

  lifecycle {
    prevent_destroy = true
  }
}

# Server access logs are delivered through the bucket ACL (AccessControl LogDeliveryWrite),
# which needs ObjectWriter ownership.
resource "aws_s3_bucket_ownership_controls" "access_logs" {
  bucket = aws_s3_bucket.access_logs.id

  rule {
    object_ownership = "ObjectWriter"
  }
}

resource "aws_s3_bucket_acl" "access_logs" {
  bucket = aws_s3_bucket.access_logs.id
  acl    = "log-delivery-write"

  depends_on = [aws_s3_bucket_ownership_controls.access_logs, aws_s3_bucket_public_access_block.this]
}

# Versioned, so a deleted or overwritten log stays recoverable for 7 days
# (NONCURRENT_VERSION_DAYS in infra/lib/constructs/access-logs-bucket.ts).
resource "aws_s3_bucket_versioning" "access_logs" {
  bucket = aws_s3_bucket.access_logs.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "access_logs" {
  bucket = aws_s3_bucket.access_logs.id

  rule {
    id     = "expire-access-logs"
    status = "Enabled"

    filter {}

    expiration {
      days = 90
    }

    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }

  # A rule with expiration days removes a delete marker only once it is as old as that; this
  # one removes it as soon as no version is left behind it.
  rule {
    id     = "remove-expired-delete-markers"
    status = "Enabled"

    filter {}

    expiration {
      expired_object_delete_marker = true
    }
  }

  depends_on = [aws_s3_bucket_versioning.access_logs]
}

# Raw uploads and pre-processed staging (documents).
resource "aws_s3_bucket" "data" {
  bucket        = "${local.name_prefix}-sources-data-${local.account_id}"
  force_destroy = !local.is_prod

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "data" {
  bucket = aws_s3_bucket.data.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_logging" "data" {
  bucket        = aws_s3_bucket.data.id
  target_bucket = aws_s3_bucket.access_logs.id
  target_prefix = "sources-data/"

  depends_on = [aws_s3_bucket_acl.access_logs]
}

# The CDK's rule has no id (S3 generates one); Terraform requires one.
resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.data.id

  rule {
    id     = "expire-extracted"
    status = "Enabled"

    filter {
      prefix = "extracted/"
    }

    expiration {
      days = 30
    }
  }

  depends_on = [aws_s3_bucket_versioning.data]
}

# The browser PUTs uploads through presigned URLs.
resource "aws_s3_bucket_cors_configuration" "data" {
  bucket = aws_s3_bucket.data.id

  cors_rule {
    allowed_origins = [local.allowed_origin]
    allowed_methods = ["PUT"]
    allowed_headers = ["Content-Type"]
    max_age_seconds = 3600
  }
}

# Settings both buckets share.
locals {
  buckets = { access_logs = aws_s3_bucket.access_logs, data = aws_s3_bucket.data }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  for_each = local.buckets
  bucket   = each.value.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "this" {
  for_each                = local.buckets
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "this" {
  for_each = local.buckets
  bucket   = each.value.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Deny"
      Principal = { AWS = "*" }
      Action    = "s3:*"
      Resource  = [each.value.arn, "${each.value.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.this]
}

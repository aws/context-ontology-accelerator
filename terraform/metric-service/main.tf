# Metric service stack: the hand-maintained Terraform twin of
# infra/lib/stacks/services/metric-service-stack.ts, the metric CRUD, OSI import/export and
# EvaluateMetrics handlers: the OSI buckets, the import-jobs table and the import queues (this file),
# the three functions, the import-drain guard and the AOSS data access policy (functions.tf), the
# alarms, metric filters and dashboard (monitoring.tf), and the SSM parameters (parameters.tf). Apply
# it after network, storage, authnz, namespace, sources, api, eni-warm and, with the playground on,
# mcp (the addDependency calls in infra/bin/app.ts).
#
# The functions' code is built by the CDK: run `node terraform/scripts/build-lambda-assets.mjs
# metric-service` before `plan` (see ../README.md).
#
# The AOSS endpoint group's ingress rule from the Lambda group on 443, which the stack adds, lives in
# the network root (security-groups.tf), as CloudFormation puts it in the network stack.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix  = "${var.resource_prefix}-${var.env}"
  stack_name   = "${local.name_prefix}-metric-service"
  account_id   = data.aws_caller_identity.current.account_id
  partition    = data.aws_partition.current.partition
  is_prod      = var.env == "prod"
  event_prefix = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  # SCLStack's tags; the stack adds no Component tag.
  common_tags = {
    Project     = var.project_tag
    Environment = var.env
  }

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function.
  brand_env = {
    GRAPH_BASE_URI      = var.graph_base_uri
    EVENT_SOURCE_PREFIX = local.event_prefix
  }

  # allowedOrigin in infra/bin/app.ts: the UI custom domain, else "*" outside prod.
  allowed_origin = var.ui_domain != "" ? "https://${var.ui_domain}" : "*"

  # eventBusName is not passed by infra/bin/app.ts: DEFAULT_EVENT_BUS_NAME.
  event_bus_name = "default"

  private_subnet_ids    = split(",", data.aws_ssm_parameter.network["private-subnet-ids"].insecure_value)
  lambda_security_group = data.aws_ssm_parameter.network["lambda-security-group-id"].insecure_value
  # metricApiSecurityGroups in metric-service-stack.ts: the metric API also reaches graph-source SPARQL endpoints.
  sparql_source_egress_security_group = data.aws_ssm_parameter.network["sparql-source-egress-security-group-id"].insecure_value

  neptune_endpoint = data.aws_ssm_parameter.storage["neptune-cluster-endpoint"].insecure_value
  # storage-stack.ts formats the Neptune data-access ARN as <cluster resource id>/*.
  neptune_cluster_arn = "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${data.aws_ssm_parameter.storage["neptune-cluster-resource-id"].insecure_value}/*"
  # athenaResultsBucketName, the storage stack's bucket, read at the storage root's CDK name.
  athena_results_bucket = data.aws_ssm_parameter.cdk["query/athena-results-bucket"].insecure_value

  roles_table_name = data.aws_ssm_parameter.authnz["roles-table-name"].insecure_value
  roles_table_arn  = data.aws_ssm_parameter.authnz["roles-table-arn"].insecure_value
  rrm_table_name   = data.aws_ssm_parameter.authnz["resource-role-mappings-table-name"].insecure_value
  rrm_table_arn    = data.aws_ssm_parameter.authnz["resource-role-mappings-table-arn"].insecure_value

  opensearch_endpoint        = data.aws_ssm_parameter.cdk["opensearch/endpoint"].insecure_value
  opensearch_collection_name = data.aws_ssm_parameter.cdk["opensearch/collection-name"].insecure_value
  opensearch_collection_arn  = data.aws_ssm_parameter.cdk["opensearch/collection-arn"].insecure_value
  sources_table_name         = data.aws_ssm_parameter.cdk["sources/sources-table-name"].insecure_value
  namespaces_table_name      = data.aws_ssm_parameter.cdk["namespace/namespaces-table-name"].insecure_value
  smus_domain_id             = data.aws_ssm_parameter.cdk["smus/domain-id"].insecure_value
  project_access_role_arn    = data.aws_ssm_parameter.cdk["smus/dz-project-access-role-arn"].insecure_value
  idempotency_table          = data.aws_ssm_parameter.cdk["authnz/idempotency-table-name"].insecure_value

  # The two tables imported by name (Table.fromTableName), so their grants name the ARN.
  table_arn_base       = "arn:${local.partition}:dynamodb:${var.aws_region}:${local.account_id}:table"
  sources_table_arn    = "${local.table_arn_base}/${local.sources_table_name}"
  namespaces_table_arn = "${local.table_arn_base}/${local.namespaces_table_name}"

  # The graph-source clusters (graphSourceNeptuneClusters).
  graph_clusters     = compact([for id in var.graph_source_neptune_clusters : trimspace(id)])
  graph_cluster_arns = [for id in local.graph_clusters : "arn:${local.partition}:neptune-db:${var.aws_region}:${local.account_id}:${id}/*"]
  graph_endpoint     = var.metric_api_graph_neptune_endpoint == null ? null : trimspace(var.metric_api_graph_neptune_endpoint)

  # aossName in infra/lib/context.ts: the prefixed name, shortened with a hash past 32 characters.
  aoss_policy_full = "${local.name_prefix}-metric-data-access"
  aoss_policy_name = length(local.aoss_policy_full) <= 32 ? local.aoss_policy_full : "${replace(substr(local.aoss_policy_full, 0, 25), "/-+$/", "")}-${substr(sha256(local.aoss_policy_full), 0, 6)}"
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# What this stack imports from the network, storage and authnz stacks (published by those roots),
# and the SSM parameters the CDK reads at their CDK names (valueForStringParameter; the
# addDependency on namespace, sources and authnz in infra/bin/app.ts).

data "aws_ssm_parameter" "network" {
  for_each = toset(["private-subnet-ids", "lambda-security-group-id", "sparql-source-egress-security-group-id"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}"
}

data "aws_ssm_parameter" "storage" {
  for_each = toset(["neptune-cluster-endpoint", "neptune-cluster-resource-id"])
  name     = "/${var.resource_prefix}/${var.env}/storage/${each.key}"
}

data "aws_ssm_parameter" "authnz" {
  for_each = toset(["roles-table-name", "roles-table-arn", "resource-role-mappings-table-name", "resource-role-mappings-table-arn"])
  name     = "/${var.resource_prefix}/${var.env}/authnz/${each.key}"
}

data "aws_ssm_parameter" "cdk" {
  for_each = toset([
    "opensearch/endpoint",
    "opensearch/collection-name",
    "opensearch/collection-arn",
    "sources/sources-table-name",
    "namespace/namespaces-table-name",
    "smus/domain-id",
    "smus/dz-project-access-role-arn",
    "authnz/idempotency-table-name",
    "query/athena-results-bucket",
  ])
  name = "${local.ssm_prefix}/${each.key}"
}

# Buckets: SSE-S3, public access blocked, TLS-only bucket policy (enforceSSL).
#
# force_destroy replaces CDK's autoDeleteObjects custom resource (Custom::S3AutoDeleteObjects, its
# provider Lambda and role, the bucket-policy statement granting that role, and the
# aws-cdk:auto-delete-objects tag).

# Access-logs bucket (AccessLogsBucket in infra/lib/constructs/access-logs-bucket.ts). The CDK
# retains it in prod and deletes it otherwise; prevent_destroy cannot depend on env, so it is set
# in every environment (see terraform/README.md for a non-prod teardown).
resource "aws_s3_bucket" "access_logs" {
  bucket        = "${local.name_prefix}-metric-logs-${local.account_id}"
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

# OSI import/export staging (OsiBucket): removalPolicy DESTROY with autoDeleteObjects in every
# environment, so no prevent_destroy.
resource "aws_s3_bucket" "osi" {
  bucket        = "${local.name_prefix}-metric-osi-${local.account_id}"
  force_destroy = true
}

resource "aws_s3_bucket_versioning" "osi" {
  bucket = aws_s3_bucket.osi.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_logging" "osi" {
  bucket        = aws_s3_bucket.osi.id
  target_bucket = aws_s3_bucket.access_logs.id
  target_prefix = "metric-osi/"

  depends_on = [aws_s3_bucket_acl.access_logs]
}

# Pinned sources and checkpoints outlive the 4-day source queue and the 14-day DLQ. The CDK's rule
# has no id (S3 generates one); Terraform requires one.
resource "aws_s3_bucket_lifecycle_configuration" "osi" {
  bucket = aws_s3_bucket.osi.id

  rule {
    id     = "expire-osi"
    status = "Enabled"

    filter {}

    expiration {
      days = 30
    }

    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }

  depends_on = [aws_s3_bucket_versioning.osi]
}

# The browser PUTs imports and GETs exports through presigned URLs.
resource "aws_s3_bucket_cors_configuration" "osi" {
  bucket = aws_s3_bucket.osi.id

  cors_rule {
    allowed_origins = [local.allowed_origin]
    allowed_methods = ["PUT", "GET"]
    allowed_headers = ["Content-Type"]
    max_age_seconds = 3600
  }
}

# Settings both buckets share.
locals {
  buckets = { access_logs = aws_s3_bucket.access_logs, osi = aws_s3_bucket.osi }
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

# Import jobs (ImportJobsTable): removalPolicy DESTROY, so no prevent_destroy.
resource "aws_dynamodb_table" "import_jobs" {
  name         = "${local.name_prefix}-metric-import-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  dynamic "attribute" {
    for_each = ["PK", "SK"]
    content {
      name = attribute.value
      type = "S"
    }
  }

  # TableEncryption.AWS_MANAGED: the aws/dynamodb KMS key.
  server_side_encryption {
    enabled = true
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}

# The import queue and its DLQ: SQS-managed encryption and a TLS-only queue policy (enforceSSL).
# max_message_size: the CDK leaves MaximumMessageSize unset, so SQS applies its default of 1 MiB;
# the aws provider sends its own default of 262144 (256 KiB) unless the size is set.

# The DLQ's visibility timeout is 6x the recovery function's 30 seconds, as Lambda's SQS guidance asks.
resource "aws_sqs_queue" "import_dlq" {
  name                       = "${local.name_prefix}-metric-import-dlq"
  message_retention_seconds  = 1209600
  visibility_timeout_seconds = 180
  max_message_size           = 1048576
  sqs_managed_sse_enabled    = true
}

resource "aws_sqs_queue" "import" {
  name                       = "${local.name_prefix}-metric-import-queue"
  message_retention_seconds  = 345600
  visibility_timeout_seconds = 900
  max_message_size           = 1048576
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.import_dlq.arn
    maxReceiveCount     = 6
  })
}

resource "aws_sqs_queue_policy" "this" {
  for_each  = { import = aws_sqs_queue.import, import_dlq = aws_sqs_queue.import_dlq }
  queue_url = each.value.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sqs:*"
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
      Effect    = "Deny"
      Principal = { AWS = "*" }
      Resource  = each.value.arn
    }]
  })
}

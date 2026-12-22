# The stack's S3 buckets: SSE-S3, public access blocked, TLS-only bucket policy (enforceSSL),
# server access logs to the stack's access-logs bucket.
#
# removalPolicy DESTROY + autoDeleteObjects outside prod: force_destroy replaces CDK's
# autoDeleteObjects custom resource (Custom::S3AutoDeleteObjects, its provider Lambda and role,
# the bucket-policy statement granting that role, and the aws-cdk:auto-delete-objects tag).
# prevent_destroy: the CDK retains the buckets in prod (terraform/README.md, retained data).

locals {
  # Keys are the bucket name suffixes; storage-stack.ts StorageStack.
  buckets = {
    "athena-results"     = { log_prefix = "athena-results/", expiration = { id = "expire-results", days = 7 }, versioned = false }
    "athena-spill"       = { log_prefix = "athena-spill/", expiration = { id = "expire-spill", days = 1 }, versioned = false }
    "ontology-artifacts" = { log_prefix = "ontology-artifacts/", expiration = null, versioned = true }
  }
}

# Access-logs bucket (AccessLogsBucket in infra/lib/constructs/access-logs-bucket.ts).

resource "aws_s3_bucket" "access_logs" {
  bucket        = "${local.name_prefix}-storage-logs-${local.account_id}"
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

  depends_on = [aws_s3_bucket_ownership_controls.access_logs, aws_s3_bucket_public_access_block.access_logs]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "access_logs" {
  bucket = aws_s3_bucket.access_logs.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "access_logs" {
  bucket                  = aws_s3_bucket.access_logs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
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

resource "aws_s3_bucket_policy" "access_logs" {
  bucket = aws_s3_bucket.access_logs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Deny"
      Principal = { AWS = "*" }
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.access_logs.arn, "${aws_s3_bucket.access_logs.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.access_logs]
}

# Athena results, Athena spill and ontology-artifacts buckets.

resource "aws_s3_bucket" "data" {
  for_each = local.buckets

  bucket        = "${local.name_prefix}-${each.key}-${local.account_id}"
  force_destroy = !local.is_prod

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  for_each = local.buckets

  bucket = aws_s3_bucket.data[each.key].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "data" {
  for_each = local.buckets

  bucket                  = aws_s3_bucket.data[each.key].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_logging" "data" {
  for_each = local.buckets

  bucket        = aws_s3_bucket.data[each.key].id
  target_bucket = aws_s3_bucket.access_logs.id
  target_prefix = each.value.log_prefix

  depends_on = [aws_s3_bucket_acl.access_logs]
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  for_each = { for k, v in local.buckets : k => v if v.expiration != null }

  bucket = aws_s3_bucket.data[each.key].id

  rule {
    id     = each.value.expiration.id
    status = "Enabled"

    filter {}

    expiration {
      days = each.value.expiration.days
    }
  }
}

resource "aws_s3_bucket_versioning" "data" {
  for_each = { for k, v in local.buckets : k => v if v.versioned }

  bucket = aws_s3_bucket.data[each.key].id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_policy" "data" {
  for_each = local.buckets

  bucket = aws_s3_bucket.data[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Deny"
      Principal = { AWS = "*" }
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.data[each.key].arn, "${aws_s3_bucket.data[each.key].arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.data]
}

# The web app PUTs custom ontologies and GETs large Turtle through presigned URLs.
resource "aws_s3_bucket_cors_configuration" "ontology_artifacts" {
  bucket = aws_s3_bucket.data["ontology-artifacts"].id

  cors_rule {
    allowed_origins = [local.allowed_origin]
    allowed_methods = ["GET", "HEAD", "PUT"]
    allowed_headers = ["*"]
    expose_headers  = ["ETag", "Content-Length", "Content-Type"]
    max_age_seconds = 3600
  }
}

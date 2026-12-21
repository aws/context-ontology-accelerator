# Web stack: the hand-maintained Terraform twin of infra/lib/stacks/foundation/web-stack.ts and its
# PublicUIConstruct (infra/lib/constructs/public-ui-construct.ts): the UI and access-log buckets, the
# CloudFront distribution with its OAC and security-headers policy, the optional custom-domain
# records, the frontend deployment (deployment.tf) and the Cognito and API patches (patches.tf).
# Apply it after auth, api, serve, mcp and edge-waf.
#
# The frontend is built before `plan`, as `cdk deploy` needs packages/web-app/dist (see
# ../README.md).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"
  account_id  = data.aws_caller_identity.current.account_id
  partition   = data.aws_partition.current.partition
  is_prod     = var.env == "prod"

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
  }

  # infra/bin/app.ts: the serve stack exists with the playground or -c serve=true (withServe); the
  # mcp stack only with the playground (mcpEnabled: Boolean(serve) && playground).
  serve_enabled = var.playground || var.serve
  mcp_enabled   = var.playground

  # deployment_mode (#1769): private serves the UI, /api/* and /agentcore/* from one internal ALB
  # (private.tf) on ui_domain; there is no CloudFront distribution.
  private_mode = var.deployment_mode == "private"

  # customDomain in infra/bin/app.ts: only when all five keys are set, and never in private mode.
  custom_domain = !local.private_mode && alltrue([for v in [var.ui_domain, var.ui_cert_arn, var.api_domain, var.api_cert_arn, var.hosted_zone_id] : v != ""])

  # isCognitoMode: config.idpType !== IdpType.OIDC, as the auth root publishes it.
  cognito                  = data.aws_ssm_parameter.auth["idp-type"].insecure_value != "OIDC"
  federated_provider_names = jsondecode(data.aws_ssm_parameter.auth["federated-provider-names"].insecure_value)

  authority             = data.aws_ssm_parameter.cdk["issuer"].insecure_value
  client_id             = data.aws_ssm_parameter.cdk["userpool-client-id"].insecure_value
  group_claim           = data.aws_ssm_parameter.cdk["authentication-group-token-name"].insecure_value
  oauth_scope           = data.aws_ssm_parameter.cdk["authentication-scopes"].insecure_value
  user_pool_id          = local.cognito ? data.aws_ssm_parameter.cognito["userpool-id"].insecure_value : ""
  cognito_domain_prefix = local.cognito ? data.aws_ssm_parameter.cognito["cognito-domain-prefix"].insecure_value : null
  rest_api_id           = data.aws_ssm_parameter.api["rest-api-id"].insecure_value
  stage_name            = data.aws_ssm_parameter.api["stage-name"].insecure_value
  api_endpoint          = local.private_mode ? "https://${var.ui_domain}/api/" : local.custom_domain ? "https://${var.api_domain}" : data.aws_ssm_parameter.api["url"].insecure_value

  web_acl_id = local.private_mode ? null : var.cloudfront_web_acl_id != "" ? var.cloudfront_web_acl_id : data.aws_ssm_parameter.cloudfront_web_acl[0].insecure_value

  # siteUrl: private mode's ALB domain, else the custom UI domain, else the generated CloudFront domain.
  site_url = local.private_mode ? "https://${var.ui_domain}" : local.custom_domain ? "https://${var.ui_domain}" : "https://${aws_cloudfront_distribution.web[0].domain_name}"
}

data "archive_file" "spa_origin_request" {
  type        = "zip"
  source_dir  = "${path.module}/../../infra/lambda/spa-origin-request"
  output_path = "${path.root}/.terraform/spa-origin-request.zip"
}

resource "aws_iam_role" "spa_origin_request" {
  name = "${local.name_prefix}-spa-origin-request"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = ["lambda.amazonaws.com", "edgelambda.amazonaws.com"]
      }
      Action = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "spa_origin_request_basic" {
  role       = aws_iam_role.spa_origin_request.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_lambda_function" "spa_origin_request" {
  provider         = aws.us_east_1
  function_name    = "${local.name_prefix}-spa-origin-request"
  role             = aws_iam_role.spa_origin_request.arn
  handler          = "index.handler"
  runtime          = "nodejs24.x"
  filename         = data.archive_file.spa_origin_request.output_path
  source_code_hash = data.archive_file.spa_origin_request.output_base64sha256
  publish          = true
  description      = "${local.name_prefix}-spa-origin-request"

  depends_on = [aws_iam_role_policy_attachment.spa_origin_request_basic]
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# The SSM parameters the CDK reads at their CDK names (valueForStringParameter): written by the auth
# root (issuer, client id; user pool id and hosted-UI prefix on the Cognito path only) and the mcp
# root (mcp/runtime-arn, only when the mcp stack exists).
data "aws_ssm_parameter" "cdk" {
  for_each = toset(concat(["issuer", "userpool-client-id", "authentication-group-token-name", "authentication-scopes"], local.mcp_enabled ? ["mcp/runtime-arn"] : []))
  name     = "${local.ssm_prefix}/${each.key}"
}

data "aws_ssm_parameter" "cognito" {
  for_each = toset(local.cognito ? ["userpool-id", "cognito-domain-prefix"] : [])
  name     = "${local.ssm_prefix}/${each.key}"
}

# What app.ts passes as props from the auth, api and serve stacks (CloudFormation exports or
# synth-time values), published by those roots.
data "aws_ssm_parameter" "auth" {
  for_each = toset(["idp-type", "federated-provider-names"])
  name     = "/${var.resource_prefix}/${var.env}/auth/${each.key}"
}

data "aws_ssm_parameter" "api" {
  for_each = toset(["url", "rest-api-id", "stage-name", "deployment-id"])
  name     = "/${var.resource_prefix}/${var.env}/api/${each.key}"
}

data "aws_ssm_parameter" "serve_runtime_arn" {
  count = local.serve_enabled ? 1 : 0
  name  = "/${var.resource_prefix}/${var.env}/serve/runtime-arn"
}

# ReadCloudFrontWebAcl (an AwsCustomResource calling ssm:GetParameter in us-east-1) replaced by a
# data source on the us-east-1 provider.
data "aws_ssm_parameter" "cloudfront_web_acl" {
  count    = var.cloudfront_web_acl_id == "" && !local.private_mode ? 1 : 0
  provider = aws.us_east_1
  name     = "/${var.resource_prefix}/edge/cloudfront-web-acl-arn"
}

# ── Access-log buckets (AccessLogsBucket, infra/lib/constructs/access-logs-bucket.ts) ──
# The CDK retains both in prod and auto-deletes their objects elsewhere.

locals {
  access_log_buckets = merge(
    {
      # UIAccessLogs: the UI bucket's server access logs, delivered through the bucket ACL.
      ui = { name = "ui-logs", ownership = "ObjectWriter" }
    },
    local.private_mode ? {
      # AlbAccessLogs (PrivateUIConstruct): ALB access logs, delivered by the log-delivery service.
      alb = { name = "alb-logs", ownership = "BucketOwnerEnforced" }
      } : {
      # CfAccessLogs: CloudFront legacy standard logs, delivered through an ACL grant CloudFront adds.
      cf = { name = "cf-logs", ownership = "BucketOwnerPreferred" }
    },
  )
}

resource "aws_s3_bucket" "access_logs" {
  for_each = local.access_log_buckets

  bucket        = "${local.name_prefix}-${each.value.name}-${local.account_id}"
  force_destroy = !local.is_prod

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_ownership_controls" "access_logs" {
  for_each = local.access_log_buckets
  bucket   = aws_s3_bucket.access_logs[each.key].id

  rule {
    object_ownership = each.value.ownership
  }
}

# AccessControl LogDeliveryWrite: the CDK's server-access-logging target.
resource "aws_s3_bucket_acl" "ui_access_logs" {
  bucket = aws_s3_bucket.access_logs["ui"].id
  acl    = "log-delivery-write"

  depends_on = [aws_s3_bucket_ownership_controls.access_logs, aws_s3_bucket_public_access_block.access_logs]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "access_logs" {
  for_each = local.access_log_buckets
  bucket   = aws_s3_bucket.access_logs[each.key].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "access_logs" {
  for_each                = local.access_log_buckets
  bucket                  = aws_s3_bucket.access_logs[each.key].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Versioned, so a deleted or overwritten log stays recoverable for 7 days
# (NONCURRENT_VERSION_DAYS in infra/lib/constructs/access-logs-bucket.ts).
resource "aws_s3_bucket_versioning" "access_logs" {
  for_each = local.access_log_buckets
  bucket   = aws_s3_bucket.access_logs[each.key].id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "access_logs" {
  for_each = local.access_log_buckets
  bucket   = aws_s3_bucket.access_logs[each.key].id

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
  for_each = local.access_log_buckets
  bucket   = aws_s3_bucket.access_logs[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Effect    = "Deny"
      Principal = { AWS = "*" }
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.access_logs[each.key].arn, "${aws_s3_bucket.access_logs[each.key].arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }], each.key == "alb" ? [local.alb_log_delivery_statement] : [])
  })

  depends_on = [aws_s3_bucket_public_access_block.access_logs]
}

# ── UI bucket (UIBucket): private, read only by the distribution through OAC ──
# RemovalPolicy.DESTROY with autoDeleteObjects in every environment.

resource "aws_s3_bucket" "ui" {
  bucket        = "${local.name_prefix}-ui-assets-${local.account_id}-${var.aws_region}"
  force_destroy = true
}

resource "aws_s3_bucket_versioning" "ui" {
  bucket = aws_s3_bucket.ui.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "ui" {
  bucket = aws_s3_bucket.ui.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "ui" {
  bucket                  = aws_s3_bucket.ui.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_logging" "ui" {
  bucket        = aws_s3_bucket.ui.id
  target_bucket = aws_s3_bucket.access_logs["ui"].id
  target_prefix = "ui-assets/"

  depends_on = [aws_s3_bucket_acl.ui_access_logs]
}

resource "aws_s3_bucket_policy" "ui" {
  bucket = aws_s3_bucket.ui.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect    = "Deny"
        Principal = { AWS = "*" }
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.ui.arn, "${aws_s3_bucket.ui.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      ],
      # Private mode: the read through COA's S3 interface endpoint (private.tf). Filtered for-expressions,
      # not a conditional, as the two statements differ in shape.
      [for st in [local.ui_read_via_vpce_statement] : st if local.private_mode],
      # S3BucketOrigin.withOriginAccessControl's grant (public mode).
      [for st in [{
        Effect    = "Allow"
        Principal = { Service = "cloudfront.amazonaws.com" }
        Action    = "s3:GetObject"
        Resource  = "${aws_s3_bucket.ui.arn}/*"
        Condition = { StringEquals = { "AWS:SourceArn" = "arn:${local.partition}:cloudfront::${local.account_id}:distribution/${try(aws_cloudfront_distribution.web[0].id, "")}" } }
      }] : st if !local.private_mode],
    )
  })

  depends_on = [aws_s3_bucket_public_access_block.ui]
}

# ── CloudFront ──

# buildContentSecurityPolicy in public-ui-construct.ts. The tokens the CDK cannot parse at synth
# (the API URL, the issuer) get their origin as Fn::Select(2, Fn::Split("/", url)); a list, not a
# set, as the CDK's Set only drops values equal at synth.
locals {
  region_s3_origins = [
    "https://*.s3.${var.aws_region}.amazonaws.com",
    "https://s3.${var.aws_region}.amazonaws.com",
    "https://*.s3.amazonaws.com",
    "https://s3.amazonaws.com",
  ]
  auth_origin       = "https://${split("/", local.authority)[2]}"
  cognito_origin    = "https://cognito-idp.${var.aws_region}.amazonaws.com"
  cognito_hosted_ui = local.cognito ? "https://${local.cognito_domain_prefix}.auth.${var.aws_region}.amazoncognito.com" : null
  # Private mode: the API and AgentCore are on the page's own origin ('self'), as
  # buildContentSecurityPolicy's sameOriginBackends.
  csp_connect_src = compact(concat([
    "'self'",
    local.private_mode ? null : "https://${split("/", local.api_endpoint)[2]}",
    local.auth_origin,
    local.serve_enabled && !local.private_mode ? "https://bedrock-agentcore.${var.aws_region}.amazonaws.com" : null,
    local.cognito_origin,
    local.cognito_hosted_ui,
  ], local.region_s3_origins))
  csp_frame_src = compact(["'self'", local.auth_origin, local.cognito_origin, local.cognito_hosted_ui])

  content_security_policy = var.content_security_policy != "" ? var.content_security_policy : join("; ", [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self' data:",
    "connect-src ${join(" ", local.csp_connect_src)}",
    "frame-src ${join(" ", local.csp_frame_src)}",
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
    "form-action 'none'",
    "upgrade-insecure-requests",
  ])
}

resource "aws_cloudfront_response_headers_policy" "security_headers" {
  count = local.private_mode ? 0 : 1
  name  = "${local.name_prefix}-security-headers"

  custom_headers_config {
    items {
      header   = "Cache-Control"
      value    = "no-store, max-age=0"
      override = false
    }
  }

  security_headers_config {
    strict_transport_security {
      access_control_max_age_sec = 63072000
      include_subdomains         = true
      preload                    = true
      override                   = true
    }
    content_type_options {
      override = true
    }
    frame_options {
      frame_option = "DENY"
      override     = true
    }
    referrer_policy {
      referrer_policy = "strict-origin-when-cross-origin"
      override        = true
    }
    content_security_policy {
      content_security_policy = local.content_security_policy
      override                = true
    }
  }
}

# The CDK names it from the construct path; Terraform under the stack name.
resource "aws_cloudfront_origin_access_control" "ui" {
  count                             = local.private_mode ? 0 : 1
  name                              = "${local.name_prefix}-web-ui-bucket"
  description                       = "" # the CDK sets none; the provider would write "Managed by Terraform"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

locals {
  ui_origin_id = "${local.name_prefix}-web-ui-bucket"
  # AWS managed cache policies (CachePolicy.CACHING_OPTIMIZED and CACHING_DISABLED).
  caching_optimized = "658327ea-f89d-4fab-a63d-7e88639e58f6"
  caching_disabled  = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
  # RUNTIME_CONFIG_FILENAME, never cached; /__auth/* only with the edge authorizer.
  uncached_paths = concat(["runtime-config.json"], var.edge_auth_version_arn != "" ? ["/__auth/*"] : [])
}

resource "aws_cloudfront_distribution" "web" {
  count               = local.private_mode ? 0 : 1
  enabled             = true
  comment             = "${local.name_prefix}-web-distribution"
  default_root_object = "index.html"
  http_version        = "http2"
  is_ipv6_enabled     = true
  web_acl_id          = local.web_acl_id
  aliases             = local.custom_domain ? [var.ui_domain] : []

  origin {
    origin_id                = local.ui_origin_id
    domain_name              = aws_s3_bucket.ui.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.ui[0].id
  }

  default_cache_behavior {
    target_origin_id           = local.ui_origin_id
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = local.caching_optimized
    response_headers_policy_id = aws_cloudfront_response_headers_policy.security_headers[0].id

    dynamic "lambda_function_association" {
      for_each = var.edge_auth_version_arn != "" ? [var.edge_auth_version_arn] : []
      content {
        event_type = "viewer-request"
        lambda_arn = lambda_function_association.value
      }
    }

    lambda_function_association {
      event_type = "origin-request"
      lambda_arn = aws_lambda_function.spa_origin_request.qualified_arn
    }
  }

  dynamic "ordered_cache_behavior" {
    for_each = local.uncached_paths
    content {
      path_pattern               = ordered_cache_behavior.value
      target_origin_id           = local.ui_origin_id
      viewer_protocol_policy     = "redirect-to-https"
      allowed_methods            = ["GET", "HEAD"]
      cached_methods             = ["GET", "HEAD"]
      compress                   = true
      cache_policy_id            = local.caching_disabled
      response_headers_policy_id = aws_cloudfront_response_headers_policy.security_headers[0].id

      dynamic "lambda_function_association" {
        for_each = var.edge_auth_version_arn != "" ? [var.edge_auth_version_arn] : []
        content {
          event_type = "viewer-request"
          lambda_arn = lambda_function_association.value
        }
      }
    }
  }

  logging_config {
    bucket          = aws_s3_bucket.access_logs["cf"].bucket_regional_domain_name
    prefix          = "cloudfront/"
    include_cookies = false
  }

  # TLS_V1_2_2021 takes effect only with the custom certificate; the CDK drops it otherwise.
  viewer_certificate {
    cloudfront_default_certificate = !local.custom_domain
    acm_certificate_arn            = local.custom_domain ? var.ui_cert_arn : null
    ssl_support_method             = local.custom_domain ? "sni-only" : null
    minimum_protocol_version       = local.custom_domain ? "TLSv1.2_2021" : null
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  lifecycle {
    # allowedOrigin in infra/bin/app.ts: in prod, the whole custom domain, not ui_domain alone.
    precondition {
      condition     = !local.is_prod || local.custom_domain
      error_message = "Production deployments require a UI custom domain for CORS. Set the custom-domain context (ui_domain, ...) or SSM config."
    }
  }

  depends_on = [aws_s3_bucket_ownership_controls.access_logs]
}

# UiAliasA and UiAliasAAAA: only with the custom domain (hostedZoneId && uiDomainName).
# Z2FDTNDATAQYW2 is CloudFront's alias hosted-zone id.
resource "aws_route53_record" "ui_alias" {
  for_each = local.custom_domain ? toset(["A", "AAAA"]) : toset([]) # never in private mode

  zone_id = var.hosted_zone_id
  name    = "${var.ui_domain}."
  type    = each.key

  alias {
    name                   = aws_cloudfront_distribution.web[0].domain_name
    zone_id                = "Z2FDTNDATAQYW2"
    evaluate_target_health = false
  }
}

# The CloudFront resources gained a count for private mode (#1769); public state keeps them.
moved {
  from = aws_cloudfront_response_headers_policy.security_headers
  to   = aws_cloudfront_response_headers_policy.security_headers[0]
}
moved {
  from = aws_cloudfront_origin_access_control.ui
  to   = aws_cloudfront_origin_access_control.ui[0]
}
moved {
  from = aws_cloudfront_distribution.web
  to   = aws_cloudfront_distribution.web[0]
}

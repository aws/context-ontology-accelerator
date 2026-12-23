# DeployWebsite (s3deploy.BucketDeployment, public-ui-construct.ts) replaced natively: its two
# sources become S3 objects, Source.asset(packages/web-app/dist) one object per file and
# Source.jsonData(runtime-config.json) one object, and its CloudFront invalidation of /* a
# terraform_data. Prune (on in the CDK) is Terraform's own: a file gone from dist is deleted. The
# CDK's handler function, its AWS CLI layer and role are dropped.

locals {
  site_dir = "${path.module}/../../packages/web-app/dist"
  # The jsonData source is synced last, so it wins over a dist file of the same name.
  site_files = setsubtract(fileset(local.site_dir, "**"), ["runtime-config.json"])

  # The content types the handler's `aws s3 sync` guesses (Python mimetypes); others get none, so
  # S3 stores binary/octet-stream for the CDK. The provider would send application/octet-stream for
  # an unset type, so that default is written here.
  content_types = {
    css         = "text/css"
    gif         = "image/gif"
    html        = "text/html"
    ico         = "image/vnd.microsoft.icon"
    jpg         = "image/jpeg"
    js          = "text/javascript"
    json        = "application/json"
    mjs         = "text/javascript"
    png         = "image/png"
    svg         = "image/svg+xml"
    txt         = "text/plain"
    wasm        = "application/wasm"
    webmanifest = "application/manifest+json"
    woff        = "font/woff"
    woff2       = "font/woff2"
    zip         = "application/zip"
  }

  # buildRuntimeConfig in web-stack.ts: optional keys absent, not null, and the flags written only
  # when true. Rendered in the CDK's key order, compact, as Source.jsonData writes it.
  version = try(trimspace(file("${path.module}/../../VERSION")), "")
  runtime_config = {
    region           = var.aws_region
    stage            = var.env
    authority        = local.authority
    clientId         = local.client_id
    groupClaim       = local.group_claim
    scope            = local.oauth_scope
    apiEndpoint      = local.api_endpoint
    serveRuntimeArn  = local.serve_enabled ? data.aws_ssm_parameter.serve_runtime_arn[0].insecure_value : null
    mcpRuntimeArn    = local.mcp_enabled ? data.aws_ssm_parameter.cdk["mcp/runtime-arn"].insecure_value : null
    agentcoreBaseUrl = local.private_mode ? "/agentcore" : null
    version          = local.version != "" ? local.version : null
    evaluatePanel    = var.evaluate_panel ? true : null
  }
  runtime_config_keys = ["region", "stage", "authority", "clientId", "groupClaim", "scope", "apiEndpoint", "serveRuntimeArn", "mcpRuntimeArn", "agentcoreBaseUrl", "version", "evaluatePanel"]
  runtime_config_json = "{${join(",", [for k in local.runtime_config_keys : "${jsonencode(k)}:${jsonencode(local.runtime_config[k])}" if local.runtime_config[k] != null])}}"
}

resource "aws_s3_object" "site" {
  for_each = local.site_files

  bucket       = aws_s3_bucket.ui.id
  key          = each.key
  source       = "${local.site_dir}/${each.key}"
  source_hash  = filemd5("${local.site_dir}/${each.key}")
  content_type = lookup(local.content_types, lower(reverse(split(".", each.key))[0]), "binary/octet-stream")
  # Private mode has no CDN in front; S3's header is what the browser sees (no-store, as CloudFront's
  # Cache-Control in public mode). Null in public mode leaves the objects as they are.
  cache_control = local.private_mode ? "no-store" : null

  depends_on = [aws_s3_bucket_versioning.ui]
}

resource "aws_s3_object" "runtime_config" {
  bucket        = aws_s3_bucket.ui.id
  key           = "runtime-config.json"
  content       = local.runtime_config_json
  content_type  = "application/json"
  cache_control = local.private_mode ? "no-store" : null

  lifecycle {
    # The CDK deploys only runtime-config.json when dist is missing (fs.existsSync in app.ts),
    # which leaves an empty site; the plan fails instead.
    precondition {
      condition     = contains(local.site_files, "index.html")
      error_message = "No packages/web-app/dist/index.html: build the frontend (`pnpm nx run coa-web-app:build`) before plan."
    }
  }

  depends_on = [aws_s3_bucket_versioning.ui]
}

# The deployment's invalidation of /* (distributionPaths), waited for as the CDK does
# (waitForDistributionInvalidation), whenever a file or the runtime config changes. Needs the AWS
# CLI on the apply host with the same credentials.
resource "terraform_data" "invalidation" {
  count = local.private_mode ? 0 : 1 # no CloudFront in private mode

  triggers_replace = {
    distribution   = aws_cloudfront_distribution.web[0].id
    files          = sha1(jsonencode({ for k, o in aws_s3_object.site : k => [o.source_hash, o.content_type] }))
    runtime_config = sha1(local.runtime_config_json)
  }

  provisioner "local-exec" {
    command = "id=$(aws cloudfront create-invalidation --distribution-id \"$DISTRIBUTION\" --paths '/*' --query Invalidation.Id --output text) && aws cloudfront wait invalidation-completed --distribution-id \"$DISTRIBUTION\" --id \"$id\""
    environment = {
      DISTRIBUTION = aws_cloudfront_distribution.web[0].id
    }
  }

  depends_on = [aws_s3_object.site, aws_s3_object.runtime_config]
}

moved {
  from = terraform_data.invalidation
  to   = terraform_data.invalidation[0]
}

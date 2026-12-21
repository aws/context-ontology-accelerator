# Auth stack: the hand-maintained Terraform twin of
# infra/lib/stacks/foundation/idp-authentication-stack.ts.

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"

  # resolveContext().ssmPrefix in infra/lib/context.ts: the prefix only, no env.
  ssm_prefix = "/${var.resource_prefix}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "foundation"
  }

  # COGNITO and SAML build the user pool; OIDC only writes the external IdP's values to SSM.
  cognito = var.idp_type != "OIDC"

  # DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_GROUP and DEFAULT_ADMIN_ROLE in infra/lib/constants.ts.
  default_admin_email = "nobody@amazon.com"
  admin_email         = coalesce(var.initial_admin_email, local.default_admin_email)
  admin_group         = "Admin"

  # initialClaimsMappings: the deploy config's mappings, plus the admin group on COGNITO and SAML.
  initial_claims_mappings = concat(
    var.claims_mappings,
    local.cognito ? [{ group_value = local.admin_group, mapped_roles = ["platform-admin"] }] : [],
  )

  saml_providers = { for p in var.saml_providers : p.name => p }
  oidc_providers = { for p in var.oidc_providers : p.name => p }

  # federatedProviderNames: SAML then OIDC, in deploy-config order.
  federated_provider_names = concat([for p in var.saml_providers : p.name], [for p in var.oidc_providers : p.name])

  # Shared by both clients; dev also allows USER_PASSWORD_AUTH for CLI sign-in.
  explicit_auth_flows = concat(var.env == "dev" ? ["ALLOW_USER_PASSWORD_AUTH"] : [], ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])
  # The clients name the providers as strings; going through the resources makes them wait
  # for the providers, as the CDK's addDependency does.
  supported_identity_providers = concat(
    ["COGNITO"],
    [for p in var.saml_providers : aws_cognito_identity_provider.saml[p.name].provider_name],
    [for p in var.oidc_providers : aws_cognito_identity_provider.oidc[p.name].provider_name],
  )

  # buildAttrMapping: the deploy config's attributeMapping on every federated provider.
  attribute_mapping = length(var.attribute_mapping) > 0 ? var.attribute_mapping : null

  # Synth-time string, also published for the web stack's CSP.
  cognito_domain_prefix = "${local.name_prefix}-auth-${data.aws_caller_identity.current.account_id}"
}

data "aws_caller_identity" "current" {}

# User pool. RemovalPolicy.DESTROY in every environment, so no prevent_destroy.
resource "aws_cognito_user_pool" "this" {
  count = local.cognito ? 1 : 0

  name                     = "${local.name_prefix}-user-pool"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  user_pool_tier           = "ESSENTIALS"

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  # keepOriginal: { email: true }: grants are looked up by email, so a new email only takes
  # effect once verified.
  user_attribute_update_settings {
    attributes_require_verification_before_update = ["email"]
  }

  password_policy {
    minimum_length    = 12
    require_lowercase = true
    require_numbers   = true
    require_symbols   = true
    require_uppercase = true
  }

  # CDK's defaults for a pool without accountRecovery and userVerification.
  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_phone_number"
      priority = 1
    }
    recovery_mechanism {
      name     = "verified_email"
      priority = 2
    }
  }

  verification_message_template {
    default_email_option = "CONFIRM_WITH_CODE"
    email_message        = "The verification code to your new account is {####}"
    email_subject        = "Verify your new account"
    sms_message          = "The verification code to your new account is {####}"
  }

  dynamic "schema" {
    for_each = var.cognito_custom_attributes
    content {
      name                = schema.key
      attribute_data_type = schema.value == "number" ? "Number" : "String"
      mutable             = true
    }
  }
}

resource "aws_cognito_user_pool_domain" "this" {
  count = local.cognito ? 1 : 0

  domain       = local.cognito_domain_prefix
  user_pool_id = aws_cognito_user_pool.this[0].id
}

# Federated providers (UserPoolIdentityProviderSaml / UserPoolIdentityProviderOidc).
resource "aws_cognito_identity_provider" "saml" {
  for_each = local.cognito ? local.saml_providers : {}

  user_pool_id  = aws_cognito_user_pool.this[0].id
  provider_name = each.key
  provider_type = "SAML"
  # UserPoolIdentityProviderSamlMetadata: the URL when set, otherwise the inline file.
  provider_details = merge(
    { IDPSignout = "false" },
    try(length(each.value.metadata_url) > 0, false) ? { MetadataURL = each.value.metadata_url } : { MetadataFile = each.value.metadata_content == null ? "" : each.value.metadata_content },
  )
  attribute_mapping = local.attribute_mapping
}

resource "aws_cognito_identity_provider" "oidc" {
  for_each = local.cognito ? local.oidc_providers : {}

  user_pool_id  = aws_cognito_user_pool.this[0].id
  provider_name = each.key
  provider_type = "OIDC"
  provider_details = {
    client_id                 = each.value.client_id
    client_secret             = var.oidc_provider_client_secrets[each.key]
    authorize_scopes          = join(" ", coalesce(each.value.scopes, ["openid", "email", "profile"]))
    attributes_request_method = "GET"
    oidc_issuer               = each.value.issuer_url
  }
  attribute_mapping = local.attribute_mapping
}

# Web client (UserPoolClient): authorization code grant, no secret.
resource "aws_cognito_user_pool_client" "web" {
  count = local.cognito ? 1 : 0

  name                                 = "${local.name_prefix}-client"
  user_pool_id                         = aws_cognito_user_pool.this[0].id
  generate_secret                      = false
  explicit_auth_flows                  = local.explicit_auth_flows
  supported_identity_providers         = local.supported_identity_providers
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  callback_urls                        = var.callback_urls
  logout_urls                          = var.logout_urls
  prevent_user_existence_errors        = "ENABLED"
  refresh_token_validity               = var.refresh_token_validity_hours * 60

  token_validity_units {
    refresh_token = "minutes"
  }

  # The web root patches these once the site URL exists (UpdateCognitoCallbacks in web-stack.ts, a
  # full updateUserPoolClient that also resets the token validities); applying auth again must not
  # undo the patch.
  lifecycle {
    ignore_changes = [callback_urls, logout_urls, refresh_token_validity, token_validity_units]
  }
}

# IDE client (McpClient): public PKCE client with a localhost redirect, 24 h access/id tokens.
resource "aws_cognito_user_pool_client" "mcp" {
  count = local.cognito ? 1 : 0

  name                                 = "${local.name_prefix}-mcp-client"
  user_pool_id                         = aws_cognito_user_pool.this[0].id
  generate_secret                      = false
  explicit_auth_flows                  = local.explicit_auth_flows
  supported_identity_providers         = local.supported_identity_providers
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  callback_urls                        = ["http://localhost:9876/oauth/callback"]
  logout_urls                          = ["http://localhost:9876/"]
  prevent_user_existence_errors        = "ENABLED"
  access_token_validity                = 1440
  id_token_validity                    = 1440
  refresh_token_validity               = 43200

  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "minutes"
  }
}

# Initial admin user and group: replaces the UserPoolUser construct
# (infra/lib/constructs/user-pool-user.ts), a Provider-framework custom resource whose Lambda
# (admin-user-handler.ts) calls AdminCreateUser, CreateGroup and AdminAddUserToGroup.
resource "aws_cognito_user" "admin" {
  count = local.cognito ? 1 : 0

  user_pool_id = aws_cognito_user_pool.this[0].id
  username     = local.admin_email
  attributes = {
    email          = local.admin_email
    email_verified = "true"
  }
  # Cognito generates the temporary password; the placeholder address is never sent one.
  message_action           = local.admin_email == local.default_admin_email ? "SUPPRESS" : null
  desired_delivery_mediums = local.admin_email == local.default_admin_email ? null : ["EMAIL"]
}

resource "aws_cognito_user_group" "admin" {
  count = local.cognito ? 1 : 0

  user_pool_id = aws_cognito_user_pool.this[0].id
  name         = local.admin_group
  description  = "Initial admin group"
}

resource "aws_cognito_user_in_group" "admin" {
  count = local.cognito ? 1 : 0

  user_pool_id = aws_cognito_user_pool.this[0].id
  username     = aws_cognito_user.admin[0].username
  group_name   = aws_cognito_user_group.admin[0].name
}

# SSM parameters the CDK writes, at their exact names. The api, serve, mcp and web stacks read
# them. COGNITO and SAML write six, OIDC four plus jwks-uri when set.
locals {
  issuer = local.cognito ? "https://cognito-idp.${var.aws_region}.amazonaws.com/${aws_cognito_user_pool.this[0].id}" : try(var.oidc_settings.issuer_url, null)

  cdk_parameters = merge(
    {
      "userpool-client-id" = local.cognito ? aws_cognito_user_pool_client.web[0].id : try(var.oidc_settings.client_id, null)
      "mcp-client-id"      = local.cognito ? aws_cognito_user_pool_client.mcp[0].id : try(var.oidc_settings.client_id, null)
      "issuer"             = local.issuer
      # DEFAULT_GROUP_CLAIM on COGNITO and SAML; the IdP's claim on OIDC.
      "authentication-group-token-name" = local.cognito ? "cognito:groups" : try(coalesce(var.oidc_settings.group_claim, "cognito:groups"), "cognito:groups")
      # DEFAULT_OIDC_SCOPES ("openid email profile") plus oidc_settings.extra_scopes on OIDC,
      # de-duplicated and space-joined; COGNITO and SAML have no oidcSettings, so the three
      # standard scopes only (resolveOauthScopes in idp-authentication-stack.ts).
      "authentication-scopes" = join(" ", distinct(concat(
        ["openid", "email", "profile"],
        local.cognito ? [] : [for s in try(var.oidc_settings.extra_scopes, []) : trimspace(s) if trimspace(s) != ""]
      )))
    },
    local.cognito ? {
      "userpool-id"           = aws_cognito_user_pool.this[0].id
      "cognito-domain-prefix" = local.cognito_domain_prefix
    } : {},
    !local.cognito && try(length(var.oidc_settings.jwks_uri) > 0, false) ? {
      "jwks-uri" = var.oidc_settings.jwks_uri
    } : {},
  )
}

resource "aws_ssm_parameter" "cdk" {
  for_each = local.cdk_parameters

  name  = "${local.ssm_prefix}/${each.key}"
  type  = "String"
  value = each.value
}

# Terraform-only: published for other Terraform roots; CDK passes these in app.ts as stack
# props. authnz takes initialClaimsMappings (its claims_mappings variable); the web stack takes
# isCognitoMode and federatedProviderNames.
locals {
  published = {
    "initial-claims-mappings"  = jsonencode(local.initial_claims_mappings)
    "idp-type"                 = var.idp_type
    "federated-provider-names" = jsonencode(local.federated_provider_names)
  }
}

resource "aws_ssm_parameter" "published" {
  for_each = local.published

  name  = "/${var.resource_prefix}/${var.env}/auth/${each.key}"
  type  = "String"
  value = each.value
}

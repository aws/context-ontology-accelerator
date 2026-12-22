variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`)."
  type        = string
}

variable "aws_region" {
  description = "Region the stack deploys to."
  type        = string
}

variable "project_tag" {
  description = "Value of the `Project` tag on every resource (CDK context `project_tag`)."
  type        = string
  default     = "semantic-context"
}

# The deploy config (SSM `/<resource_prefix>/config`, SsmConfig in infra/lib/types.ts) as
# IdpAuthenticationStack.fromSsmConfig reads it. Each default is the CDK's for a config
# without that key.

variable "idp_type" {
  description = "Deploy config `idpType` (or CDK context `idpType`): COGNITO, SAML or OIDC. OIDC creates no Cognito resources."
  type        = string
  default     = "COGNITO"

  validation {
    condition     = contains(["COGNITO", "SAML", "OIDC"], var.idp_type)
    error_message = "idp_type must be COGNITO, SAML or OIDC (IdpType in infra/lib/types.ts)."
  }
}

variable "oidc_settings" {
  description = "Deploy config `oidcSettings`: the external OIDC IdP used directly when idp_type is OIDC."
  type = object({
    issuer_url   = string
    client_id    = string
    jwks_uri     = optional(string)
    group_claim  = optional(string)
    extra_scopes = optional(list(string))
  })
  default = null

  # The two checks at the top of the OIDC branch of the stack constructor.
  validation {
    condition     = var.idp_type != "OIDC" || var.oidc_settings != null
    error_message = "oidcSettings is required when idpType is OIDC"
  }
  validation {
    condition     = var.idp_type != "OIDC" || var.oidc_settings == null || try(trimspace(var.oidc_settings.client_id) != "" && trimspace(var.oidc_settings.issuer_url) != "", false)
    error_message = "OIDC clientId and issuerUrl must be non-empty strings"
  }
}

variable "claims_mappings" {
  description = "Deploy config `claimsMappings`: IdP group to role grants. The stack adds the initial admin group on COGNITO and SAML (see initial_claims_mappings)."
  type = list(object({
    group_value  = string
    mapped_roles = list(string)
  }))
  default = []
}

variable "initial_admin_email" {
  description = "Deploy config `initialAdminEmail`: username and email of the initial admin user. Null keeps the CDK placeholder, which is never sent a password."
  type        = string
  default     = null

  # validateProps in infra/lib/lambdas/admin-user-handler.ts.
  validation {
    condition     = var.initial_admin_email == null || can(regex("^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$", var.initial_admin_email))
    error_message = "Email must be a valid email address format"
  }
}

variable "saml_providers" {
  description = "Deploy config `samlProviders`: SAML IdPs federated through the user pool, each with metadata_url or metadata_content."
  type = list(object({
    name             = string
    metadata_url     = optional(string)
    metadata_content = optional(string)
  }))
  default = []

  validation {
    condition     = alltrue([for p in var.saml_providers : p.name != ""])
    error_message = "SAML provider name is required"
  }
  # getProviderName in aws-cdk-lib UserPoolIdentityProviderSaml.
  validation {
    condition     = alltrue([for p in var.saml_providers : length(p.name) >= 3 && length(p.name) <= 32])
    error_message = "Expected provider name to be between 3 and 32 characters."
  }
  # CDK fails the synth on the duplicate construct id Saml-<name>.
  validation {
    condition     = length(distinct([for p in var.saml_providers : p.name])) == length(var.saml_providers)
    error_message = "Two SAML providers share a name."
  }
}

variable "oidc_providers" {
  description = "Deploy config `oidcProviders`: OIDC IdPs federated through the user pool. Their client secrets are in oidc_provider_client_secrets."
  type = list(object({
    name       = string
    client_id  = string
    issuer_url = string
    scopes     = optional(list(string))
  }))
  default = []

  validation {
    condition     = alltrue([for p in var.oidc_providers : p.name != ""])
    error_message = "OIDC provider name is required"
  }
  # getProviderName in aws-cdk-lib UserPoolIdentityProviderOidc.
  validation {
    condition     = alltrue([for p in var.oidc_providers : length(p.name) >= 3 && length(p.name) <= 32])
    error_message = "Expected provider name to be between 3 and 32 characters."
  }
  validation {
    condition     = alltrue([for p in var.oidc_providers : can(regex("^[^_\\p{Z}][\\p{L}\\p{M}\\p{S}\\p{N}\\p{P}][^_\\p{Z}]+$", p.name))])
    error_message = "Expected provider name must match [^_\\p{Z}][\\p{L}\\p{M}\\p{S}\\p{N}\\p{P}][^_\\p{Z}]+."
  }
  # CDK fails the synth on the duplicate construct id Oidc-<name>.
  validation {
    condition     = length(distinct([for p in var.oidc_providers : p.name])) == length(var.oidc_providers)
    error_message = "Two OIDC providers share a name."
  }
}

# The deploy config's `oidcProviders[].clientSecret`, split out so it never sits in a tfvars
# file: pass it as TF_VAR_oidc_provider_client_secrets (`{}` when there are no OIDC providers).
variable "oidc_provider_client_secrets" {
  description = "Client secret of each federated OIDC provider, keyed by provider name."
  type        = map(string)
  sensitive   = true
  # Empty when there are no federated OIDC providers; otherwise pass it as
  # TF_VAR_oidc_provider_client_secrets, never in a tfvars file.
  default = {}

  validation {
    condition     = alltrue([for p in var.oidc_providers : try(var.oidc_provider_client_secrets[p.name] != "", false)])
    error_message = "oidc_provider_client_secrets needs a non-empty secret for every oidc_providers name."
  }
}

variable "cognito_custom_attributes" {
  description = "Deploy config `cognitoCustomAttributes`: custom user pool attributes, name to \"string\" or \"number\" (anything but \"number\" is a string, as in fromSsmConfig)."
  type        = map(string)
  default     = {}
}

variable "attribute_mapping" {
  description = "Deploy config `attributeMapping`: user pool attribute to IdP attribute, applied to every federated provider."
  type        = map(string)
  default     = {}
}

variable "refresh_token_validity_hours" {
  description = "Deploy config `refreshTokenValidityHours`: refresh token lifetime of the web client."
  type        = number
  default     = 12

  # validateDuration in aws-cdk-lib UserPoolClient: 60 minutes to 10 years, in whole minutes.
  validation {
    condition     = var.refresh_token_validity_hours * 60 >= 60 && var.refresh_token_validity_hours * 60 <= 10 * 365 * 24 * 60 && floor(var.refresh_token_validity_hours * 60) == var.refresh_token_validity_hours * 60
    error_message = "refreshTokenValidity: Must be a duration between 60 minutes and 3650 days (inclusive), in whole minutes."
  }
}

# CDK context keys read by the COGNITO and SAML branch.

variable "callback_urls" {
  description = "OAuth callback URLs of the web client (CDK context `callbackUrls`)."
  type        = list(string)
  default     = ["https://localhost/authenticate/"]

  validation {
    condition     = var.idp_type == "OIDC" || (length(var.callback_urls) > 0 && alltrue([for u in var.callback_urls : can(regex("^https://.+", u))]))
    error_message = "callbackUrls must be a non-empty array of HTTPS URLs"
  }
}

variable "logout_urls" {
  description = "OAuth logout URLs of the web client (CDK context `logoutUrls`)."
  type        = list(string)
  default     = ["https://localhost/"]

  validation {
    condition     = var.idp_type == "OIDC" || (length(var.logout_urls) > 0 && alltrue([for u in var.logout_urls : can(regex("^https://.+", u))]))
    error_message = "logoutUrls must be a non-empty array of HTTPS URLs"
  }
}

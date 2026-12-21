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

variable "claims_mappings" {
  description = <<-EOT
    IdP group to role mappings seeded into the resource-role-mappings table as GLOBAL grants.
    CDK builds this list in IdpAuthenticationStack (initialClaimsMappings): the deploy config's
    `claimsMappings`, then, on the COGNITO and SAML idp types, the initial admin group
    (DEFAULT_ADMIN_GROUP) mapped to DEFAULT_ADMIN_ROLE. The default is that list for a deploy
    config without `claimsMappings`.
  EOT
  type = list(object({
    group_value  = string
    mapped_roles = list(string)
  }))
  default = [
    { group_value = "Admin", mapped_roles = ["platform-admin"] },
  ]

  # The seed items are keyed "<group>-<role>", so two different pairs must not share a key
  # (group "a-b" with role "c" and group "a" with role "b-c"); CDK fails the synth on the
  # same duplicate construct id.
  validation {
    condition = (
      length(distinct(flatten([for m in var.claims_mappings : [for r in m.mapped_roles : "${m.group_value}-${r}"]]))) ==
      length(distinct(flatten([for m in var.claims_mappings : [for r in m.mapped_roles : jsonencode([m.group_value, r])]])))
    )
    error_message = "Two claims_mappings (group, role) pairs collide on the seed key \"<group>-<role>\"; rename a group or role."
  }
}

# The stack's three CfnOutputs; the domain id is also the one value another stack imports.

output "domain_id" {
  description = "SMUS domain ID"
  value       = local.domain_id
}

output "domain_arn" {
  description = "SMUS domain ARN"
  value       = awscc_datazone_domain.smus.arn
}

output "login_role_arn" {
  description = "SMUS admin login role ARN"
  value       = aws_iam_role.login.arn
}

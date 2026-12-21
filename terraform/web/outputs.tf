# The stack's CfnOutputs (PublicUIConstruct). No stack takes a prop or export from it, so the root
# publishes no SSM parameter.

output "distribution_domain_name" {
  description = "CloudFront distribution domain name"
  value       = local.private_mode ? null : aws_cloudfront_distribution.web[0].domain_name
}

output "distribution_id" {
  description = "CloudFront distribution ID"
  value       = local.private_mode ? null : aws_cloudfront_distribution.web[0].id
}

output "website_url" {
  description = "Website URL"
  value       = local.private_mode ? "https://${var.ui_domain}" : "https://${aws_cloudfront_distribution.web[0].domain_name}"
}

output "alb_dns_name" {
  description = "Private mode: internal ALB DNS name. Point ui_domain at it unless private_zone_id is set."
  value       = local.private_mode ? aws_lb.front_door[0].dns_name : null
}

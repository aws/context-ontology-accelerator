# The stack's CfnOutput. No stack imports a value from it: the web stack reads the SSM parameter.

output "cloudfront_web_acl_arn" {
  description = "CLOUDFRONT WAF WebACL ARN"
  value       = aws_wafv2_web_acl.cloudfront.arn
}

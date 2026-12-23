# What the other stacks import from the network stack (the CDK cross-stack exports),
# plus the stack's two CfnOutputs (VpcId, ServiceNamespaceArn).

output "vpc_id" {
  description = "SemanticContext VPC ID"
  value       = awscc_ec2_vpc.main.id
}

output "vpc_cidr_block" {
  value = awscc_ec2_vpc.main.cidr_block
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "aoss_vpc_endpoint_id" {
  description = "OpenSearch Serverless data-plane (aoss-data) interface endpoint"
  value       = awscc_ec2_vpc_endpoint.interface["Aoss"].id
}

output "service_namespace_id" {
  value = aws_service_discovery_private_dns_namespace.services.id
}

output "service_namespace_arn" {
  description = "Shared Cloud Map namespace ARN for service discovery"
  value       = aws_service_discovery_private_dns_namespace.services.arn
}

output "neptune_security_group_id" {
  value = aws_security_group.neptune.id
}

output "ecs_security_group_id" {
  value = aws_security_group.ecs.id
}

output "lambda_security_group_id" {
  value = aws_security_group.lambda.id
}

output "authorizer_security_group_id" {
  value = aws_security_group.authorizer.id
}

output "discovery_ocsp_security_group_id" {
  value = aws_security_group.discovery_ocsp.id
}

output "sparql_source_egress_security_group_id" {
  value = aws_security_group.sparql_source_egress.id
}

output "aoss_security_group_id" {
  value = aws_security_group.aoss.id
}

output "connector_security_group_id" {
  value = aws_security_group.connector.id
}

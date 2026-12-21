# The stack's two CfnOutputs; the cluster ARN is also the one value another stack imports.

output "vkg_cluster_arn" {
  description = "VKG ECS cluster ARN"
  value       = aws_ecs_cluster.vkg.arn
}

output "vkg_endpoint_pattern" {
  description = "VKG endpoint pattern (per-namespace: vkg-{ns}.domain:port)"
  value       = local.endpoint
}

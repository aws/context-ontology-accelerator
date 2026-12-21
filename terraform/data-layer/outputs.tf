# The stack's CfnOutput (no export: later stacks name the function).

output "data_layer_api_fn_arn" {
  description = "Data Layer API Lambda function ARN"
  value       = aws_lambda_function.api.arn
}

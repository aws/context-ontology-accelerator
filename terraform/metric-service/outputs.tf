# The stack's CfnOutput (no export: later stacks name the function).

output "metric_api_fn_arn" {
  description = "Metric API Lambda function ARN"
  value       = aws_lambda_function.fn["MetricApiFn"].arn
}

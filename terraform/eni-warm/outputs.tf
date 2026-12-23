# The stack has no CfnOutput and no stack imports a value from it: the other stacks only wait for it.

output "function_names" {
  value = { for k, f in aws_lambda_function.eni_warm : k => f.function_name }
}

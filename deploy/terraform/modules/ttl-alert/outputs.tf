# alert_email is deliberately not an output.
output "topic_arn" {
  description = "ARN of the SNS topic that receives ttl alerts."
  value       = aws_sns_topic.this.arn
}

output "function_name" {
  description = "Name of the ttl-alert Lambda function."
  value       = aws_lambda_function.this.function_name
}

output "role_arn" {
  description = "ARN of the Lambda execution role."
  value       = aws_iam_role.this.arn
}

output "log_group_name" {
  description = "Name of the Lambda's CloudWatch log group."
  value       = aws_cloudwatch_log_group.this.name
}

output "jobs_queue_url" {
  description = "URL of the jobs queue."
  value       = aws_sqs_queue.jobs.url
}

output "jobs_queue_arn" {
  description = "ARN of the jobs queue."
  value       = aws_sqs_queue.jobs.arn
}

output "jobs_dlq_arn" {
  description = "ARN of the jobs dead-letter queue."
  value       = aws_sqs_queue.jobs_dlq.arn
}

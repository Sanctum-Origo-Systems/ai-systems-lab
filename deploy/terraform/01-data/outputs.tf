# A later layer of this stage receives the outputs it declares as variables (see layers.toml).

output "aws_region" {
  description = "AWS region this stack runs in. The later layers must use the same one."
  value       = var.aws_region
}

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

output "results_bucket_name" {
  description = "Name of the results bucket."
  value       = aws_s3_bucket.results.id
}

output "results_bucket_arn" {
  description = "ARN of the results bucket."
  value       = aws_s3_bucket.results.arn
}

output "prometheus_workspace_arn" {
  description = "ARN of the AMP workspace."
  value       = aws_prometheus_workspace.serving.arn
}

output "prometheus_endpoint" {
  description = "Endpoint of the AMP workspace, with its trailing slash. Collectors add api/v1/remote_write to it."
  value       = aws_prometheus_workspace.serving.prometheus_endpoint
}

output "amp_query_endpoint" {
  description = "Base URL of the AMP workspace, for a Grafana Prometheus data source with SigV4 authentication. Grafana adds /api/v1/query itself."
  value       = trimsuffix(aws_prometheus_workspace.serving.prometheus_endpoint, "/")
}

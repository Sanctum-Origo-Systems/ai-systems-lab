# ---------------------------------------------------------------------------
# Service logs: one log group per service, so each can be read and filtered alone.
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "service" {
  #checkov:skip=CKV_AWS_158:Decided: AWS-managed encryption instead of a customer-managed KMS key. Service logs hold job ids, timings and fictitious prompts, and a lab stack torn down after every demo gains little from its own key.
  #checkov:skip=CKV_AWS_338:Decided: 7-day retention. Logs are read while a load test runs or right after it; measured results are kept in the repository, so a year of logs would only add storage cost.
  for_each = toset(["admission", "worker", "autoscaler"])

  name              = "/${local.name}/${each.key}"
  retention_in_days = 7

  tags = {
    Name = "${local.name}-${each.key}"
  }
}

# ---------------------------------------------------------------------------
# Output. Kept here rather than in outputs.tf so this file is self-contained.
# ---------------------------------------------------------------------------

output "log_group_names" {
  description = "CloudWatch log group name for each service, keyed by admission, worker and autoscaler."
  value       = { for service, group in aws_cloudwatch_log_group.service : service => group.name }
}

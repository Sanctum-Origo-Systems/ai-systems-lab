locals {
  name = "ai-systems-lab-01"
}

resource "aws_sqs_queue" "jobs_dlq" {
  name                    = "${local.name}-jobs-dlq"
  sqs_managed_sse_enabled = true

  # A message keeps its original enqueue time when it is redriven, so the DLQ keeps
  # messages longer (14 days, the maximum) than the jobs queue's default 4 days.
  message_retention_seconds = 1209600

  tags = {
    Name = "${local.name}-jobs-dlq"
  }
}

resource "aws_sqs_queue" "jobs" {
  name                    = "${local.name}-jobs"
  sqs_managed_sse_enabled = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.jobs_dlq.arn
    maxReceiveCount     = var.max_receive_count
  })

  tags = {
    Name = "${local.name}-jobs"
  }
}

# Deny-only policy: it refuses plaintext HTTP and grants nothing. Access comes from
# identity policies on the roles that use the queue.
resource "aws_sqs_queue_policy" "jobs" {
  queue_url = aws_sqs_queue.jobs.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sqs:*"
        Resource  = aws_sqs_queue.jobs.arn
        Condition = {
          Bool = {
            "aws:SecureTransport" = "false"
          }
        }
      },
    ]
  })
}

# The DLQ holds failed jobs' payloads, so it gets the same TLS-only rule.
resource "aws_sqs_queue_policy" "jobs_dlq" {
  queue_url = aws_sqs_queue.jobs_dlq.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sqs:*"
        Resource  = aws_sqs_queue.jobs_dlq.arn
        Condition = {
          Bool = {
            "aws:SecureTransport" = "false"
          }
        }
      },
    ]
  })
}

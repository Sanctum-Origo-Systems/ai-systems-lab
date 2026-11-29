# Alert-only: the function reads tags and publishes to SNS. It never deletes,
# stops or modifies anything, so Terraform state stays the single source of truth.

data "archive_file" "handler" {
  type        = "zip"
  source_file = "${path.module}/../../../lambda/ttl_alert/handler.py"
  output_path = "${path.module}/build/ttl_alert.zip"
}

# ---------------------------------------------------------------------------
# Alert topic
# ---------------------------------------------------------------------------

resource "aws_sns_topic" "this" {
  #checkov:skip=CKV_AWS_26:Decided: no SSE on the topic. A KMS-encrypted topic needs kms:GenerateDataKey and kms:Decrypt on the publisher's role, which would widen the least-privilege role; messages hold only resource ARNs and ttl tag values.
  name = var.function_name

  tags = {
    Name = var.function_name
  }
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.this.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "this" {
  #checkov:skip=CKV_AWS_158:Decided: AWS-managed encryption instead of a customer-managed KMS key. The log holds no secrets, and a lab stack torn down after every demo gains little from its own key.
  #checkov:skip=CKV_AWS_338:A daily alert log is only useful for about a week; 7 days keeps CloudWatch storage cost near zero.
  name              = "/aws/lambda/${var.function_name}"
  retention_in_days = 7

  tags = {
    Name = var.function_name
  }
}

# ---------------------------------------------------------------------------
# Execution role: tag reads, publish to this topic, write to this log group.
# ---------------------------------------------------------------------------

resource "aws_iam_role" "this" {
  name = var.function_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })

  tags = {
    Name = var.function_name
  }
}

resource "aws_iam_role_policy" "this" {
  #checkov:skip=CKV_AWS_355:tag:GetResources does not support resource-level permissions, so its Resource must be "*". It is read-only.
  name = var.function_name
  role = aws_iam_role.this.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTags"
        Effect   = "Allow"
        Action   = ["tag:GetResources"]
        Resource = "*"
      },
      {
        Sid      = "PublishAlert"
        Effect   = "Allow"
        Action   = ["sns:Publish"]
        Resource = aws_sns_topic.this.arn
      },
      {
        Sid    = "WriteLogs"
        Effect = "Allow"
        Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [
          aws_cloudwatch_log_group.this.arn,
          "${aws_cloudwatch_log_group.this.arn}:*",
        ]
      },
    ]
  })
}

# No managed policies: an empty exclusive list removes any attached outside this module.
resource "aws_iam_role_policy_attachments_exclusive" "this" {
  role_name   = aws_iam_role.this.name
  policy_arns = []
}

# ---------------------------------------------------------------------------
# Function
# ---------------------------------------------------------------------------

resource "aws_lambda_function" "this" {
  #checkov:skip=CKV_AWS_50:Decided: no X-Ray. Tracing needs xray:PutTraceSegments on the role, and a once-a-day function with two API calls has nothing to trace.
  #checkov:skip=CKV_AWS_116:Decided: no dead-letter queue. A failed scheduled run is retried by EventBridge and shows in the log group; the next day's run reports the same resources.
  #checkov:skip=CKV_AWS_117:Decided: not in a VPC. The function calls only public AWS APIs, and a VPC would need NAT or interface endpoints that cost money while idle.
  #checkov:skip=CKV_AWS_173:Decided: AWS-managed encryption for environment variables. They hold a topic ARN and a tag value, no secrets.
  #checkov:skip=CKV_AWS_272:Decided: no code signing. The package is one file built from this repository by archive_file at plan time.
  function_name    = var.function_name
  role             = aws_iam_role.this.arn
  runtime          = "python3.13"
  handler          = "handler.handler"
  filename         = data.archive_file.handler.output_path
  source_code_hash = data.archive_file.handler.output_base64sha256
  timeout          = 60
  memory_size      = 128

  # One run at a time is all a daily check needs.
  reserved_concurrent_executions = 1

  environment {
    variables = {
      LAB_TTL_ALERT_TOPIC_ARN   = aws_sns_topic.this.arn
      LAB_TTL_ALERT_PROJECT_TAG = var.project_tag
    }
  }

  # The log group must exist first, or Lambda creates one with no retention.
  depends_on = [aws_cloudwatch_log_group.this, aws_iam_role_policy.this]

  tags = {
    Name = var.function_name
  }
}

# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_event_rule" "schedule" {
  name                = var.function_name
  description         = "Run the ttl-alert check."
  schedule_expression = var.schedule_expression

  tags = {
    Name = var.function_name
  }
}

resource "aws_cloudwatch_event_target" "lambda" {
  rule = aws_cloudwatch_event_rule.schedule.name
  arn  = aws_lambda_function.this.arn
}

resource "aws_lambda_permission" "events" {
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.this.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.schedule.arn
}

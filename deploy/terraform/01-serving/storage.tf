# ---------------------------------------------------------------------------
# Results bucket: workers write each job's output under jobs/<job_id>/.
# ---------------------------------------------------------------------------

resource "aws_s3_bucket" "results" {
  #checkov:skip=CKV_AWS_18:Decided: no S3 access logging. Every reader and writer is one of this stack's own roles, and a logging bucket would be a second bucket to secure and tear down for a lab stack that lives a few days.
  #checkov:skip=CKV_AWS_21:Decided: no versioning. Results expire after 7 days and a job can be rerun to rebuild its output; noncurrent versions would outlive the expiry rule and keep storage cost growing.
  #checkov:skip=CKV_AWS_144:Decided: no cross-region replication. Job results are reproducible by rerunning the job, so a second-region copy buys nothing for a short-lived lab stack.
  #checkov:skip=CKV_AWS_145:Decided: SSE-S3 instead of a customer-managed KMS key. Results hold fictitious lab output, and a KMS key would add kms:Decrypt and kms:GenerateDataKey to every worker role plus a monthly key charge.
  #checkov:skip=CKV2_AWS_62:Decided: no event notifications. Job completion is reported through the jobs queue and the admission service, not by reacting to S3 writes.
  bucket_prefix = "${local.name}-results-"

  tags = {
    Name = "${local.name}-results"
  }
}

resource "aws_s3_bucket_public_access_block" "results" {
  bucket = aws_s3_bucket.results.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# ACLs are disabled: the bucket owner owns every object and access comes only from policies.
resource "aws_s3_bucket_ownership_controls" "results" {
  bucket = aws_s3_bucket.results.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "results" {
  bucket = aws_s3_bucket.results.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Deny-only policy: it refuses plaintext HTTP and grants nothing. Access comes from
# identity policies on the roles that use the bucket.
resource "aws_s3_bucket_policy" "results" {
  bucket = aws_s3_bucket.results.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource = [
          aws_s3_bucket.results.arn,
          "${aws_s3_bucket.results.arn}/*",
        ]
        Condition = {
          Bool = {
            "aws:SecureTransport" = "false"
          }
        }
      },
    ]
  })

  # S3 rejects concurrent changes to one bucket's configuration, so apply the policy last.
  depends_on = [aws_s3_bucket_public_access_block.results]
}

# Only job results expire. Anything written outside jobs/ is kept until the stack is destroyed.
resource "aws_s3_bucket_lifecycle_configuration" "results" {
  bucket = aws_s3_bucket.results.id

  rule {
    id     = "expire-job-results"
    status = "Enabled"

    filter {
      prefix = "jobs/"
    }

    expiration {
      days = 7
    }
  }

  # Bucket-wide, but it removes only unfinished upload parts, never objects: a worker
  # killed mid-upload leaves parts that are billed but never listed.
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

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
# Outputs. Kept here rather than in outputs.tf so this file is self-contained.
# ---------------------------------------------------------------------------

output "results_bucket_name" {
  description = "Name of the results bucket."
  value       = aws_s3_bucket.results.id
}

output "results_bucket_arn" {
  description = "ARN of the results bucket."
  value       = aws_s3_bucket.results.arn
}

output "log_group_names" {
  description = "CloudWatch log group name for each service, keyed by admission, worker and autoscaler."
  value       = { for service, group in aws_cloudwatch_log_group.service : service => group.name }
}

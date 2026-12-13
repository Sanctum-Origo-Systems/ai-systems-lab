# Offline data layer test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-data init -backend=false && terraform -chdir=deploy/terraform/01-data test
#
# Expected values are written out rather than read back from the resources, so a reference to
# the wrong resource cannot match itself. The overrides give each queue its own ARN and URL.

mock_provider "aws" {}

override_resource {
  target = aws_sqs_queue.jobs
  values = {
    id  = "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs"
    url = "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs"
    arn = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
  }
}

override_resource {
  target = aws_sqs_queue.jobs_dlq
  values = {
    id  = "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs-dlq"
    url = "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs-dlq"
    arn = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs-dlq"
  }
}

override_resource {
  target = aws_s3_bucket.results
  values = {
    id  = "ai-systems-lab-01-results-example"
    arn = "arn:aws:s3:::ai-systems-lab-01-results-example"
  }
}

override_resource {
  target = aws_prometheus_workspace.serving
  values = {
    arn                 = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
    prometheus_endpoint = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
  }
}

variables {
  ttl = "2026-12-31"
}

run "defaults" {
  command = apply

  # -------------------------------------------------------------------------
  # Queues
  # -------------------------------------------------------------------------

  assert {
    condition = (
      jsondecode(aws_sqs_queue.jobs.redrive_policy).deadLetterTargetArn == "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs-dlq" &&
      jsondecode(aws_sqs_queue.jobs.redrive_policy).maxReceiveCount == 3
    )
    error_message = "The jobs queue must move a job to the dead-letter queue after 3 receives by default."
  }

  assert {
    condition = (
      aws_sqs_queue.jobs.name == "ai-systems-lab-01-jobs" &&
      aws_sqs_queue.jobs_dlq.name == "ai-systems-lab-01-jobs-dlq" &&
      aws_sqs_queue.jobs.sqs_managed_sse_enabled &&
      aws_sqs_queue.jobs_dlq.sqs_managed_sse_enabled &&
      aws_sqs_queue.jobs_dlq.message_retention_seconds == 1209600
    )
    error_message = "Both queues must keep their names and SSE, and the dead-letter queue its 14-day retention."
  }

  assert {
    condition = alltrue([
      for queue, policy in {
        "ai-systems-lab-01-jobs"     = aws_sqs_queue_policy.jobs
        "ai-systems-lab-01-jobs-dlq" = aws_sqs_queue_policy.jobs_dlq
      } :
      policy.queue_url == "https://sqs.us-east-1.amazonaws.com/111111111111/${queue}" &&
      length(jsondecode(policy.policy).Statement) == 1 &&
      jsondecode(policy.policy).Statement[0].Effect == "Deny" &&
      jsondecode(policy.policy).Statement[0].Principal == "*" &&
      jsondecode(policy.policy).Statement[0].Action == "sqs:*" &&
      jsondecode(policy.policy).Statement[0].Resource == "arn:aws:sqs:us-east-1:111111111111:${queue}" &&
      jsondecode(policy.policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    ])
    error_message = "Each queue's policy must only deny requests without TLS, on that queue."
  }

  # -------------------------------------------------------------------------
  # Results bucket
  # -------------------------------------------------------------------------

  assert {
    condition = (
      aws_s3_bucket_public_access_block.results.bucket == "ai-systems-lab-01-results-example" &&
      aws_s3_bucket_public_access_block.results.block_public_acls &&
      aws_s3_bucket_public_access_block.results.block_public_policy &&
      aws_s3_bucket_public_access_block.results.ignore_public_acls &&
      aws_s3_bucket_public_access_block.results.restrict_public_buckets
    )
    error_message = "All four public access settings must be on for the results bucket."
  }

  assert {
    condition = (
      aws_s3_bucket_server_side_encryption_configuration.results.bucket == "ai-systems-lab-01-results-example" &&
      one(one(aws_s3_bucket_server_side_encryption_configuration.results.rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    )
    error_message = "The results bucket must encrypt objects with SSE-S3 by default."
  }

  assert {
    condition = (
      aws_s3_bucket_lifecycle_configuration.results.bucket == "ai-systems-lab-01-results-example" &&
      join(",", [
        for rule in aws_s3_bucket_lifecycle_configuration.results.rule : rule.id if length(rule.expiration) > 0
      ]) == "expire-job-results"
    )
    error_message = "Only the expire-job-results rule may expire objects."
  }

  assert {
    condition = alltrue([
      for rule in aws_s3_bucket_lifecycle_configuration.results.rule :
      rule.status == "Enabled" && one(rule.filter).prefix == "jobs/" && one(rule.expiration).days == 7
      if rule.id == "expire-job-results"
    ])
    error_message = "Objects under jobs/ must expire after 7 days."
  }

  assert {
    condition = (
      aws_s3_bucket_policy.results.bucket == "ai-systems-lab-01-results-example" &&
      length(jsondecode(aws_s3_bucket_policy.results.policy).Statement) == 1 &&
      jsondecode(aws_s3_bucket_policy.results.policy).Statement[0].Effect == "Deny" &&
      jsondecode(aws_s3_bucket_policy.results.policy).Statement[0].Principal == "*" &&
      jsondecode(aws_s3_bucket_policy.results.policy).Statement[0].Action == "s3:*" &&
      jsondecode(aws_s3_bucket_policy.results.policy).Statement[0].Resource == [
        "arn:aws:s3:::ai-systems-lab-01-results-example",
        "arn:aws:s3:::ai-systems-lab-01-results-example/*",
      ] &&
      jsondecode(aws_s3_bucket_policy.results.policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    )
    error_message = "The bucket policy must only deny requests without TLS, on the bucket and its objects."
  }

  # -------------------------------------------------------------------------
  # Outputs
  # -------------------------------------------------------------------------

  assert {
    condition     = output.aws_region == "us-east-1"
    error_message = "aws_region must default to us-east-1."
  }

  assert {
    condition     = output.jobs_queue_url == "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs"
    error_message = "jobs_queue_url must be the jobs queue's URL."
  }

  assert {
    condition     = output.jobs_queue_arn == "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
    error_message = "jobs_queue_arn must be the jobs queue's ARN."
  }

  assert {
    condition     = output.jobs_dlq_arn == "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs-dlq"
    error_message = "jobs_dlq_arn must be the dead-letter queue's ARN."
  }

  assert {
    condition     = output.results_bucket_name == "ai-systems-lab-01-results-example"
    error_message = "results_bucket_name must be the bucket's name."
  }

  assert {
    condition     = output.results_bucket_arn == "arn:aws:s3:::ai-systems-lab-01-results-example"
    error_message = "results_bucket_arn must be the bucket's ARN."
  }

  assert {
    condition     = output.prometheus_workspace_arn == "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
    error_message = "prometheus_workspace_arn must be the workspace's ARN."
  }

  assert {
    condition     = output.prometheus_endpoint == "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
    error_message = "prometheus_endpoint must be the workspace's endpoint, with its trailing slash."
  }

  assert {
    condition     = output.amp_query_endpoint == "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef"
    error_message = "amp_query_endpoint must be the workspace's base URL."
  }
}

run "inputs_reach_the_resources" {
  command = apply

  variables {
    aws_region        = "us-west-2"
    max_receive_count = 5
  }

  assert {
    condition     = jsondecode(aws_sqs_queue.jobs.redrive_policy).maxReceiveCount == 5
    error_message = "max_receive_count must reach the redrive policy."
  }

  assert {
    condition     = output.aws_region == "us-west-2"
    error_message = "The aws_region output must be the variable."
  }
}

run "rejects_bad_ttl" {
  command = plan

  variables {
    ttl = "next friday"
  }

  expect_failures = [var.ttl]
}

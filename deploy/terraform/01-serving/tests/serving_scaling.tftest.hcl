# Offline scaling test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-serving init -backend=false && terraform -chdir=deploy/terraform/01-serving test
#
# The Auto Scaling group ignores changes to desired_capacity, so a run that finds the group
# in the state sees the old count. Every run that reads the count therefore uses plan, which
# saves no state, and the one apply comes last.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  # The provider validates the ARNs and the launch template ID that one resource passes to
  # another, so these mocks return real-shaped ones.
  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:111111111111:log-group:/ai-systems-lab-01/service"
    }
  }

  mock_resource "aws_lb" {
    defaults = {
      arn      = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/ai-systems-lab-01-admission/0123456789abcdef"
      dns_name = "internal-ai-systems-lab-01-admission.example.com"
    }
  }

  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01/0123456789abcdef"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::111111111111:role/ai-systems-lab-01-role"
    }
  }

  mock_resource "aws_ecs_cluster" {
    defaults = {
      arn = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
    }
  }

  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/ai-systems-lab-01-service:1"
    }
  }

  mock_resource "aws_launch_template" {
    defaults = {
      id = "lt-0123456789abcdef0"
    }
  }

  mock_resource "aws_autoscaling_group" {
    defaults = {
      arn = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"
    }
  }
}

variables {
  ttl                  = "2026-12-31"
  inference_backend    = "vllm"
  vpc_id               = "vpc-0123456789abcdef0"
  private_subnet_ids   = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  ecr_repository_arn   = "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab-01"
  ecr_repository_url   = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01"
  serving_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  bedrock_model_arn    = "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0"

  gpu_ami_id              = "ami-0123456789abcdef0"
  vllm_ecr_repository_url = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lab/vllm"
  vllm_ecr_repository_arn = "arn:aws:ecr:us-east-1:111111111111:repository/lab/vllm"
  vllm_image_digest       = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  weights_bucket_name     = "example-lab-weights"
  weights_prefix          = "models/lab-fictional-chat-7b"
  model_revision          = "0123456789abcdef0123456789abcdef01234567"
  served_model_name       = "lab-fictional-chat-7b"

  # Required by observability.tf.
  adot_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

  # Outputs of 01-data.
  jobs_queue_arn           = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
  results_bucket_arn       = "arn:aws:s3:::ai-systems-lab-01-results-example"
  prometheus_workspace_arn = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
  prometheus_endpoint      = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
}

# ---------------------------------------------------------------------------
# Sizes
# ---------------------------------------------------------------------------

run "vllm_defaults_to_zero_instances" {
  command = plan

  assert {
    condition = (
      aws_autoscaling_group.gpu.min_size == 0 &&
      aws_autoscaling_group.gpu.desired_capacity == 0 &&
      aws_autoscaling_group.gpu.max_size == 1
    )
    error_message = "With vllm and the defaults the group must be 0 minimum, 0 desired and 1 maximum."
  }
}

run "vllm_starts_the_desired_count" {
  command = plan

  variables {
    gpu_desired = 1
  }

  assert {
    condition = (
      aws_autoscaling_group.gpu.min_size == 0 &&
      aws_autoscaling_group.gpu.desired_capacity == 1 &&
      aws_autoscaling_group.gpu.max_size == 1
    )
    error_message = "With gpu_desired = 1 the group must be 0 minimum, 1 desired and 1 maximum."
  }
}

run "vllm_accepts_the_largest_sizes" {
  command = plan

  variables {
    gpu_max_size = 4
    gpu_desired  = 4
  }

  assert {
    condition = (
      aws_autoscaling_group.gpu.min_size == 0 &&
      aws_autoscaling_group.gpu.desired_capacity == 4 &&
      aws_autoscaling_group.gpu.max_size == 4
    )
    error_message = "The group must take its maximum and desired count from the variables, and keep a minimum of 0."
  }
}

run "bedrock_runs_no_gpu_instance" {
  command = plan

  variables {
    inference_backend = "bedrock"
    gpu_desired       = 1
  }

  assert {
    condition = (
      aws_autoscaling_group.gpu.min_size == 0 &&
      aws_autoscaling_group.gpu.desired_capacity == 0 &&
      aws_autoscaling_group.gpu.max_size == 0
    )
    error_message = "With bedrock the minimum, desired count and maximum must all be 0, whatever gpu_desired is."
  }
}

# ---------------------------------------------------------------------------
# Refused values
# ---------------------------------------------------------------------------

run "rejects_max_size_of_zero" {
  command = plan

  variables {
    gpu_max_size = 0
  }

  expect_failures = [var.gpu_max_size]
}

run "rejects_max_size_above_four" {
  command = plan

  variables {
    gpu_max_size = 5
  }

  expect_failures = [var.gpu_max_size]
}

run "rejects_fractional_max_size" {
  command = plan

  variables {
    gpu_max_size = 1.5
  }

  expect_failures = [var.gpu_max_size]
}

run "rejects_negative_desired" {
  command = plan

  variables {
    gpu_desired = -1
  }

  expect_failures = [var.gpu_desired]
}

run "rejects_desired_above_max_size" {
  command = plan

  variables {
    gpu_max_size = 2
    gpu_desired  = 3
  }

  expect_failures = [var.gpu_desired]
}

# ---------------------------------------------------------------------------
# Scaling policy and outputs. The ARN and the DNS name exist only after an apply.
# ---------------------------------------------------------------------------

run "policy_and_outputs_name_the_group" {
  command = apply

  assert {
    condition = (
      length(aws_iam_role_policy.autoscaler_scaling) == 1 &&
      length(jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement) == 1 &&
      jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement[0].Resource == [aws_autoscaling_group.gpu.arn]
    )
    error_message = "The scaling policy's only resource must be the GPU Auto Scaling group's ARN."
  }

  assert {
    condition     = output.gpu_asg_name == "ai-systems-lab-01-gpu"
    error_message = "gpu_asg_name must be the group's fixed name."
  }

  assert {
    condition     = output.vllm_base_url == "http://internal-ai-systems-lab-01-admission.example.com:8000"
    error_message = "vllm_base_url must be plain HTTP to port 8000 on the load balancer's DNS name."
  }
}

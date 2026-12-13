# Offline scaling test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-platform init -backend=false && terraform -chdir=deploy/terraform/01-platform test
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
  ttl                = "2026-12-31"
  inference_backend  = "vllm"
  vpc_id             = "vpc-0123456789abcdef0"
  private_subnet_ids = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]

  gpu_ami_id              = "ami-0123456789abcdef0"
  vllm_ecr_repository_url = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lab/vllm"
  vllm_ecr_repository_arn = "arn:aws:ecr:us-east-1:111111111111:repository/lab/vllm"
  vllm_image_digest       = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  weights_bucket_name     = "example-lab-weights"
  weights_prefix          = "models/lab-fictional-chat-7b"
  model_revision          = "0123456789abcdef0123456789abcdef01234567"
  served_model_name       = "lab-fictional-chat-7b"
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
# Outputs. The ARN and the DNS name exist only after an apply.
# ---------------------------------------------------------------------------

run "policy_and_outputs_name_the_group" {
  command = apply

  # The scaling policy is in 01-serving and takes its one resource from this output. The
  # vllm_backend run in 01-serving's serving_iam.tftest.hcl checks the policy itself.
  assert {
    condition     = output.gpu_asg_arn == "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"
    error_message = "gpu_asg_arn, the scaling policy's only resource, must be the GPU Auto Scaling group's ARN."
  }

  assert {
    condition     = output.gpu_asg_name == "ai-systems-lab-01-gpu"
    error_message = "gpu_asg_name must be the group's fixed name."
  }

  assert {
    condition     = output.vllm_base_url == "http://internal-ai-systems-lab-01-admission.example.com:8000"
    error_message = "vllm_base_url must be plain HTTP to port 8000 on the load balancer's DNS name."
  }

  assert {
    condition     = output.gpu_max_size == aws_autoscaling_group.gpu.max_size
    error_message = "With vllm, gpu_max_size must be the group's own maximum."
  }
}

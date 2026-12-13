# Offline handoff test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-platform init -backend=false && terraform -chdir=deploy/terraform/01-platform test
#
# Checks the values 01-serving receives. The overrides give both target groups and all three
# security groups their own IDs, so an output that names the wrong one cannot pass. The Auto
# Scaling group's outputs are checked in serving_scaling.tftest.hcl.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/ai-systems-lab-01-admission/0123456789abcdef"
    }
  }

  mock_resource "aws_launch_template" {
    defaults = {
      id = "lt-0123456789abcdef0"
    }
  }
}

override_resource {
  target = aws_ecs_cluster.serving
  values = {
    id  = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
    arn = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
  }
}

override_resource {
  target = aws_lb_target_group.admission
  values = {
    arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
  }
}

override_resource {
  target = aws_lb_target_group.vllm
  values = {
    arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-vllm/fedcba9876543210"
  }
}

override_resource {
  target = aws_security_group.alb
  values = {
    id = "sg-0aaaaaaaaaaaaaaaa"
  }
}

override_resource {
  target = aws_security_group.admission
  values = {
    id = "sg-0bbbbbbbbbbbbbbbb"
  }
}

override_resource {
  target = aws_security_group.gpu
  values = {
    id = "sg-0cccccccccccccccc"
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

run "hands_over_its_resources" {
  command = apply

  assert {
    condition     = output.inference_backend == "vllm"
    error_message = "inference_backend must be the variable."
  }

  assert {
    condition     = join(",", output.private_subnet_ids) == "subnet-0123456789abcdef0,subnet-0fedcba9876543210"
    error_message = "private_subnet_ids must be the variable."
  }

  assert {
    condition     = output.ecs_cluster_arn == "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
    error_message = "ecs_cluster_arn must be the cluster's ARN."
  }

  assert {
    condition     = output.service_security_group_id == "sg-0bbbbbbbbbbbbbbbb"
    error_message = "service_security_group_id must be the admission security group's ID."
  }

  assert {
    condition     = output.admission_target_group_arn == "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
    error_message = "admission_target_group_arn must be the admission target group's ARN."
  }

  assert {
    condition     = output.served_model_name == "lab-fictional-chat-7b"
    error_message = "served_model_name must be the variable."
  }

  assert {
    condition     = output.vllm_max_model_len == 8192 && output.gpu_max_size == 1
    error_message = "vllm_max_model_len and gpu_max_size must be the variables' defaults."
  }
}

run "hands_over_the_other_backend" {
  command = plan

  variables {
    inference_backend  = "bedrock"
    vllm_max_model_len = 4096
    gpu_max_size       = 3
  }

  assert {
    condition     = output.inference_backend == "bedrock"
    error_message = "inference_backend must be the variable, not a fixed value."
  }

  # With bedrock the group's own maximum is 0, and the output is still the variable.
  assert {
    condition     = output.vllm_max_model_len == 4096 && output.gpu_max_size == 3
    error_message = "vllm_max_model_len and gpu_max_size must be the variables, not fixed values."
  }
}

run "rejects_unknown_backend" {
  command = plan

  variables {
    inference_backend = "example"
  }

  expect_failures = [var.inference_backend]
}

run "rejects_bad_ttl" {
  command = plan

  variables {
    ttl = "next friday"
  }

  expect_failures = [var.ttl]
}

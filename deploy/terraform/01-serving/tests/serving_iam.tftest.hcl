# Offline IAM test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-serving init -backend=false && terraform -chdir=deploy/terraform/01-serving test
#
# Each run applies the root against the mock with one inference_backend and inspects
# the rendered inline policies.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
    }
  }

  mock_resource "aws_s3_bucket" {
    defaults = {
      arn = "arn:aws:s3:::ai-systems-lab-01-results-example"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:111111111111:log-group:/ai-systems-lab-01/service"
    }
  }

  # The listener validates both ARNs, so the mock must return real-shaped ones.
  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/ai-systems-lab-01-admission/0123456789abcdef"
    }
  }

  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
    }
  }
}

variables {
  ttl                = "2026-12-31"
  vpc_id             = "vpc-0123456789abcdef0"
  vpc_cidr           = "10.40.0.0/16"
  private_subnet_ids = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  ecr_repository_arn = "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab-01"
  gpu_asg_arn        = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"
  bedrock_model_arn  = "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0"
}

run "vllm_backend" {
  command = apply

  variables {
    inference_backend = "vllm"
  }

  assert {
    condition     = length(aws_iam_role_policy.bedrock) == 0
    error_message = "No Bedrock policy may exist when inference_backend is vllm."
  }

  assert {
    condition = length(flatten([
      for policy in concat(
        [
          aws_iam_role_policy.execution.policy,
          aws_iam_role_policy.admission.policy,
          aws_iam_role_policy.worker.policy,
          aws_iam_role_policy.autoscaler.policy,
        ],
        aws_iam_role_policy.autoscaler_scaling[*].policy,
        ) : [
        for statement in jsondecode(policy).Statement : [
          for action in flatten([statement.Action]) : action if startswith(action, "bedrock:")
        ]
      ]
    ])) == 0
    error_message = "No policy may contain a Bedrock action when inference_backend is vllm."
  }

  assert {
    condition     = length(aws_iam_role_policy.autoscaler_scaling) == 1 && aws_iam_role_policy.autoscaler_scaling[0].role == aws_iam_role.task["autoscaler"].id
    error_message = "With vllm the autoscaler task role must get the Auto Scaling policy."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement[0].Action == ["autoscaling:SetDesiredCapacity"]
      && jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement[0].Resource == [var.gpu_asg_arn]
      && length(jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement) == 1
    )
    error_message = "The Auto Scaling grant must be SetDesiredCapacity on the GPU ASG ARN only."
  }

  assert {
    condition = length(flatten([
      for policy in [
        aws_iam_role_policy.admission.policy,
        aws_iam_role_policy.worker.policy,
        aws_iam_role_policy.autoscaler.policy,
        aws_iam_role_policy.autoscaler_scaling[0].policy,
        ] : [
        for statement in jsondecode(policy).Statement : [
          for action in flatten([statement.Action]) : action
          if startswith(action, "ecr:") || startswith(action, "logs:")
        ]
      ]
    ])) == 0
    error_message = "No task role may hold an ecr: or logs: action."
  }

  assert {
    condition = alltrue([
      for trust in concat(
        [aws_iam_role.execution.assume_role_policy],
        [for role in aws_iam_role.task : role.assume_role_policy],
      ) :
      length(jsondecode(trust).Statement) == 1
      && jsondecode(trust).Statement[0].Effect == "Allow"
      && jsondecode(trust).Statement[0].Principal == { Service = "ecs-tasks.amazonaws.com" }
      && jsondecode(trust).Statement[0].Action == "sts:AssumeRole"
      && jsondecode(trust).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111111111111"
    ])
    error_message = "Every role must trust only ecs-tasks.amazonaws.com in this account."
  }
}

run "bedrock_backend" {
  command = apply

  variables {
    inference_backend = "bedrock"
  }

  assert {
    condition     = length(aws_iam_role_policy.autoscaler_scaling) == 0
    error_message = "No Auto Scaling policy may exist when inference_backend is bedrock."
  }

  assert {
    condition = length([
      for statement in jsondecode(aws_iam_role_policy.autoscaler.policy).Statement : statement
      if anytrue([for action in flatten([statement.Action]) : startswith(action, "autoscaling:")])
    ]) == 0
    error_message = "With bedrock the autoscaler policy must hold no Auto Scaling action."
  }

  assert {
    condition     = toset(keys(aws_iam_role_policy.bedrock)) == toset(["admission", "worker"])
    error_message = "The Bedrock policy must go to admission and worker only."
  }

  assert {
    condition = alltrue([
      for service, policy in aws_iam_role_policy.bedrock :
      policy.role == aws_iam_role.task[service].id
      && length(jsondecode(policy.policy).Statement) == 1
      && jsondecode(policy.policy).Statement[0].Action == ["bedrock:InvokeModelWithResponseStream"]
      && jsondecode(policy.policy).Statement[0].Resource == [var.bedrock_model_arn]
    ])
    error_message = "Each Bedrock policy must be InvokeModelWithResponseStream on the one model ARN, on its own service's role."
  }

  assert {
    condition = length(flatten([
      for policy in [
        aws_iam_role_policy.execution.policy,
        aws_iam_role_policy.autoscaler.policy,
        ] : [
        for statement in jsondecode(policy).Statement : [
          for action in flatten([statement.Action]) : action if startswith(action, "bedrock:")
        ]
      ]
    ])) == 0
    error_message = "Neither the execution role nor the autoscaler may hold a Bedrock action."
  }

  assert {
    condition = length(flatten([
      for policy in concat(
        [
          aws_iam_role_policy.admission.policy,
          aws_iam_role_policy.worker.policy,
          aws_iam_role_policy.autoscaler.policy,
        ],
        [for policy in aws_iam_role_policy.bedrock : policy.policy],
        ) : [
        for statement in jsondecode(policy).Statement : [
          for action in flatten([statement.Action]) : action
          if startswith(action, "ecr:") || startswith(action, "logs:")
        ]
      ]
    ])) == 0
    error_message = "No task role may hold an ecr: or logs: action."
  }
}

run "vllm_requires_gpu_asg_arn" {
  command = plan

  variables {
    inference_backend = "vllm"
    gpu_asg_arn       = null
  }

  expect_failures = [var.gpu_asg_arn]
}

run "bedrock_rejects_wildcard_model_arn" {
  command = plan

  variables {
    inference_backend = "bedrock"
    bedrock_model_arn = "arn:aws:bedrock:us-east-1::foundation-model/*"
  }

  expect_failures = [var.bedrock_model_arn]
}

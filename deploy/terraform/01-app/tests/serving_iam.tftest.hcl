# Offline IAM test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-app init -backend=false && terraform -chdir=deploy/terraform/01-app test
#
# Each run applies the root against the mock with one inference_backend and inspects
# the rendered inline policies.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:111111111111:log-group:/ai-systems-lab-01/service"
    }
  }

  # The task definitions validate their role ARNs, and the services take the task
  # definition ARNs, so these mocks must return real-shaped ones.
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::111111111111:role/ai-systems-lab-01-role"
    }
  }

  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/ai-systems-lab-01-service:1"
    }
  }
}

variables {
  ttl                  = "2026-12-31"
  ecr_repository_arn   = "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab-01"
  ecr_repository_url   = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01"
  serving_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  bedrock_model_arn    = "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0"

  # Required by observability.tf.
  adot_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

  # Outputs of 01-platform. Each run sets inference_backend, the last one.
  private_subnet_ids         = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  ecs_cluster_arn            = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
  service_security_group_id  = "sg-0123456789abcdef0"
  admission_target_group_arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
  gpu_asg_arn                = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"
  gpu_asg_name               = "ai-systems-lab-01-gpu"
  gpu_max_size               = 2
  vllm_base_url              = "http://internal-ai-systems-lab-01-admission.example.com:8000"
  served_model_name          = "lab-fictional-chat-7b"
  vllm_max_model_len         = 4096

  # Outputs of 01-data.
  jobs_queue_arn           = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
  jobs_queue_url           = "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs"
  results_bucket_arn       = "arn:aws:s3:::ai-systems-lab-01-results-example"
  results_bucket_name      = "ai-systems-lab-01-results-example"
  prometheus_workspace_arn = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
  prometheus_endpoint      = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
}

run "exec_disabled_by_default" {
  command = apply

  variables {
    inference_backend = "vllm"
  }

  assert {
    condition     = length(aws_iam_role_policy.admission_exec) == 0
    error_message = "With admission_exec_enabled at its default, no ECS Exec grant may exist."
  }

  assert {
    condition = (
      !aws_ecs_service.admission.enable_execute_command &&
      !aws_ecs_service.worker.enable_execute_command &&
      !aws_ecs_service.autoscaler.enable_execute_command
    )
    error_message = "With admission_exec_enabled at its default, no service may enable ECS Exec."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] : jsondecode(definition)[0].readonlyRootFilesystem
    ])
    error_message = "With admission_exec_enabled at its default, every container must have a read-only root."
  }
}

run "exec_enabled_on_admission" {
  command = apply

  variables {
    inference_backend      = "vllm"
    admission_exec_enabled = true
  }

  assert {
    condition     = length(aws_iam_role_policy.admission_exec) == 1 && aws_iam_role_policy.admission_exec[0].role == aws_iam_role.task["admission"].id
    error_message = "With admission_exec_enabled the ECS Exec grant must exist, on the admission task role."
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.admission_exec[0].policy).Statement) == 1 &&
      toset(jsondecode(aws_iam_role_policy.admission_exec[0].policy).Statement[0].Action) == toset([
        "ssmmessages:CreateControlChannel",
        "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel",
        "ssmmessages:OpenDataChannel",
      ]) &&
      jsondecode(aws_iam_role_policy.admission_exec[0].policy).Statement[0].Resource == ["*"]
    )
    error_message = "The ECS Exec grant must be the four ssmmessages channel actions only."
  }

  assert {
    condition = (
      aws_ecs_service.admission.enable_execute_command &&
      !aws_ecs_service.worker.enable_execute_command &&
      !aws_ecs_service.autoscaler.enable_execute_command
    )
    error_message = "With admission_exec_enabled only the admission service may enable ECS Exec."
  }

  assert {
    condition = (
      !jsondecode(aws_ecs_task_definition.admission.container_definitions)[0].readonlyRootFilesystem &&
      jsondecode(aws_ecs_task_definition.worker.container_definitions)[0].readonlyRootFilesystem &&
      jsondecode(aws_ecs_task_definition.autoscaler.container_definitions)[0].readonlyRootFilesystem
    )
    error_message = "With admission_exec_enabled only the admission container may have a writable root."
  }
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
      jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement[0].Action == ["autoscaling:SetDesiredCapacity"] &&
      jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement[0].Resource == ["arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"] &&
      length(jsondecode(aws_iam_role_policy.autoscaler_scaling[0].policy).Statement) == 1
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
      length(jsondecode(trust).Statement) == 1 &&
      jsondecode(trust).Statement[0].Effect == "Allow" &&
      jsondecode(trust).Statement[0].Principal == { Service = "ecs-tasks.amazonaws.com" } &&
      jsondecode(trust).Statement[0].Action == "sts:AssumeRole" &&
      jsondecode(trust).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111111111111"
    ])
    error_message = "Every role must trust only ecs-tasks.amazonaws.com in this account."
  }

  # The whole statement, so a Condition fails this too: a GetObject request carries no
  # s3:prefix key, and a missing object would be a 403 again.
  assert {
    condition = alltrue([
      for policy in [aws_iam_role_policy.admission.policy, aws_iam_role_policy.worker.policy] :
      jsonencode([
        for statement in jsondecode(policy).Statement : statement
        if contains(flatten([statement.Action]), "s3:ListBucket")
        ]) == jsonencode([
        {
          Sid      = "ListResultsBucket"
          Effect   = "Allow"
          Action   = ["s3:ListBucket"]
          Resource = ["arn:aws:s3:::ai-systems-lab-01-results-example"]
        },
      ])
    ])
    error_message = "Admission and worker must each list the results bucket itself, with no Condition."
  }

  assert {
    condition = length(flatten([
      for policy in concat(
        [
          aws_iam_role_policy.execution.policy,
          aws_iam_role_policy.autoscaler.policy,
        ],
        aws_iam_role_policy.autoscaler_scaling[*].policy,
        ) : [
        for statement in jsondecode(policy).Statement : [
          for action in flatten([statement.Action]) : action if startswith(action, "s3:")
        ]
      ]
    ])) == 0
    error_message = "Neither the execution role nor the autoscaler may hold an S3 action."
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
      policy.role == aws_iam_role.task[service].id &&
      length(jsondecode(policy.policy).Statement) == 1 &&
      jsondecode(policy.policy).Statement[0].Action == ["bedrock:InvokeModelWithResponseStream"] &&
      jsondecode(policy.policy).Statement[0].Resource == [var.bedrock_model_arn]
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

  # The same statement as with vllm: listing the bucket doesn't depend on the backend.
  assert {
    condition = alltrue([
      for policy in [aws_iam_role_policy.admission.policy, aws_iam_role_policy.worker.policy] :
      jsonencode([
        for statement in jsondecode(policy).Statement : statement
        if contains(flatten([statement.Action]), "s3:ListBucket")
        ]) == jsonencode([
        {
          Sid      = "ListResultsBucket"
          Effect   = "Allow"
          Action   = ["s3:ListBucket"]
          Resource = ["arn:aws:s3:::ai-systems-lab-01-results-example"]
        },
      ])
    ])
    error_message = "Admission and worker must each list the results bucket itself, with no Condition."
  }

  assert {
    condition = length(flatten([
      for policy in [
        aws_iam_role_policy.execution.policy,
        aws_iam_role_policy.autoscaler.policy,
        ] : [
        for statement in jsondecode(policy).Statement : [
          for action in flatten([statement.Action]) : action if startswith(action, "s3:")
        ]
      ]
    ])) == 0
    error_message = "Neither the execution role nor the autoscaler may hold an S3 action."
  }
}

run "bedrock_rejects_wildcard_model_arn" {
  command = plan

  variables {
    inference_backend = "bedrock"
    bedrock_model_arn = "arn:aws:bedrock:us-east-1::foundation-model/*"
  }

  expect_failures = [var.bedrock_model_arn]
}

# The other side of platform.tftest.hcl in 01-platform, which checks that these values are the
# cluster's, the admission security group's and the admission target group's.
run "services_run_on_the_platform_layer" {
  command = apply

  variables {
    inference_backend = "vllm"
  }

  assert {
    condition = alltrue([
      for service in [aws_ecs_service.admission, aws_ecs_service.worker, aws_ecs_service.autoscaler] :
      service.cluster == "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
    ])
    error_message = "Every service must run on the platform layer's cluster."
  }

  assert {
    condition = alltrue([
      for service in [aws_ecs_service.admission, aws_ecs_service.worker, aws_ecs_service.autoscaler] :
      toset(one(service.network_configuration).security_groups) == toset(["sg-0123456789abcdef0"]) &&
      toset(one(service.network_configuration).subnets) == toset(["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]) &&
      !one(service.network_configuration).assign_public_ip
    ])
    error_message = "Every service must use only the platform layer's security group and private subnets, with no public IP."
  }

  assert {
    condition = (
      one(aws_ecs_service.admission.load_balancer).target_group_arn == "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef" &&
      length(aws_ecs_service.worker.load_balancer) == 0 &&
      length(aws_ecs_service.autoscaler.load_balancer) == 0
    )
    error_message = "Only the admission service may register in the platform layer's target group."
  }
}

run "rejects_bad_values_from_the_platform_layer" {
  command = plan

  variables {
    inference_backend          = "vllm"
    ecs_cluster_arn            = "arn:aws:ecs:us-east-1:111111111111:cluster/*"
    service_security_group_id  = "sg-*"
    admission_target_group_arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/*"
    gpu_asg_arn                = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:*:autoScalingGroupName/ai-systems-lab-01-gpu"
    gpu_asg_name               = "ai-systems-lab-01-*"
    gpu_max_size               = 0
    vllm_base_url              = "http://internal-ai-systems-lab-01-admission.example.com:8000/"
    served_model_name          = "lab fictional chat"
    vllm_max_model_len         = 4096.5
  }

  expect_failures = [
    var.ecs_cluster_arn,
    var.service_security_group_id,
    var.admission_target_group_arn,
    var.gpu_asg_arn,
    var.gpu_asg_name,
    var.gpu_max_size,
    var.vllm_base_url,
    var.served_model_name,
    var.vllm_max_model_len,
  ]
}

run "rejects_bad_values_from_the_data_layer" {
  command = plan

  variables {
    inference_backend        = "vllm"
    jobs_queue_arn           = "arn:aws:sqs:us-east-1:111111111111:*"
    jobs_queue_url           = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
    results_bucket_arn       = "arn:aws:s3:::ai-systems-lab-01-results-*"
    results_bucket_name      = "arn:aws:s3:::ai-systems-lab-01-results-example"
    prometheus_workspace_arn = "arn:aws:aps:us-east-1:111111111111:workspace/*"
    prometheus_endpoint      = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-example"
  }

  expect_failures = [
    var.jobs_queue_arn,
    var.jobs_queue_url,
    var.results_bucket_arn,
    var.results_bucket_name,
    var.prometheus_workspace_arn,
    var.prometheus_endpoint,
  ]
}

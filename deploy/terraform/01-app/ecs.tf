# ---------------------------------------------------------------------------
# ECS on Fargate: one task definition and service each for admission, worker and
# autoscaler. All three run the one serving image, pinned by digest, in the
# private subnets with no public IP. Their cluster, security group and target
# group come from 01-platform.
#
# Every task also runs the ADOT collector sidecar, defined in observability.tf.
#
# Every service container runs as uid/gid 10001, drops all Linux capabilities and has a
# read-only root file system, with an ephemeral volume at /tmp for temp files.
# The one exception is ECS Exec: the SSM agent it injects must write to the
# container's file system, so when admission_exec_enabled is true the admission
# container (and only it) gets a writable root. Worker and autoscaler never
# allow Exec and are always read-only.
# ---------------------------------------------------------------------------

locals {
  # What every service gets. The addresses come from the earlier layers' outputs.
  shared_env = merge(
    {
      LAB_AWS_REGION        = var.aws_region
      LAB_INFERENCE_BACKEND = var.inference_backend
      LAB_QUEUE_BACKEND     = "sqs"
      LAB_JOB_QUEUE_URL     = var.jobs_queue_url
    },
    var.inference_backend == "vllm" ? {
      LAB_VLLM_BASE_URL      = var.vllm_base_url
      LAB_VLLM_MODEL         = var.served_model_name
      LAB_VLLM_MAX_MODEL_LEN = tostring(var.vllm_max_model_len)
    } : {},
  )

  # Only for admission and worker: the autoscaler's role can't reach the bucket.
  results_env = {
    LAB_OBJECT_STORE_BACKEND = "s3"
    LAB_RESULTS_BUCKET       = var.results_bucket_name
  }

  # Only vllm has a GPU group to resize. gpu_max_size is also the group's own maximum.
  actuator_env = var.inference_backend == "vllm" ? {
    LAB_AUTOSCALER_ACTUATOR     = "asg"
    LAB_ASG_NAME                = var.gpu_asg_name
    LAB_AUTOSCALER_MAX_REPLICAS = tostring(var.gpu_max_size)
    } : {
    LAB_AUTOSCALER_ACTUATOR = "dry_run"
  }

  # Each service's environment. The per-service map carries the values of
  # deploy/env/aws-ec2.env or deploy/env/aws-bedrock.env. It is merged first, so every value
  # set here wins over it.
  container_env = {
    admission = merge(var.admission_env, local.shared_env, local.results_env, {
      LAB_SERVICE_NAME = "admission"
      LAB_HTTP_HOST    = "0.0.0.0"
      LAB_HTTP_PORT    = "8080"
    })
    worker = merge(var.worker_env, local.shared_env, local.results_env, {
      LAB_SERVICE_NAME = "worker"
    })
    autoscaler = merge(var.autoscaler_env, local.shared_env, local.actuator_env, {
      LAB_SERVICE_NAME = "autoscaler"
    })
  }
}

# ---------------------------------------------------------------------------
# Task definitions. Container environments are built with a for expression
# over a map, which Terraform iterates in key order, so the list is sorted by
# name and plans stay stable.
# ---------------------------------------------------------------------------

resource "aws_ecs_task_definition" "admission" {
  family                   = "${local.name}-admission"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.admission_cpu
  memory                   = var.admission_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["admission"].arn

  volume {
    name = "tmp"
  }

  container_definitions = jsonencode([
    {
      name      = "admission"
      image     = "${var.ecr_repository_url}@${var.serving_image_digest}"
      essential = true
      command   = ["python", "-m", "lab_serving.admission"]
      user      = "10001:10001"
      # ECS Exec needs a writable root file system; see the header of this file.
      readonlyRootFilesystem = !var.admission_exec_enabled
      environment            = [for name, value in merge(local.container_env["admission"], local.tracing_env) : { name = name, value = value }]
      portMappings = [
        {
          containerPort = 8080
          protocol      = "tcp"
        },
      ]
      mountPoints = [
        {
          sourceVolume  = "tmp"
          containerPath = "/tmp"
          readOnly      = false
        },
      ]
      linuxParameters = {
        initProcessEnabled = true
        capabilities = {
          drop = ["ALL"]
        }
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.service["admission"].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "admission"
        }
      }
    },
    local.adot_container["admission"],
  ])

  tags = {
    Name = "${local.name}-admission"
  }
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${local.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.worker_cpu
  memory                   = var.worker_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["worker"].arn

  volume {
    name = "tmp"
  }

  container_definitions = jsonencode([
    {
      name                   = "worker"
      image                  = "${var.ecr_repository_url}@${var.serving_image_digest}"
      essential              = true
      command                = ["python", "-m", "lab_serving.worker"]
      user                   = "10001:10001"
      readonlyRootFilesystem = true
      environment            = [for name, value in merge(local.container_env["worker"], local.tracing_env) : { name = name, value = value }]
      mountPoints = [
        {
          sourceVolume  = "tmp"
          containerPath = "/tmp"
          readOnly      = false
        },
      ]
      linuxParameters = {
        capabilities = {
          drop = ["ALL"]
        }
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.service["worker"].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "worker"
        }
      }
    },
    local.adot_container["worker"],
  ])

  tags = {
    Name = "${local.name}-worker"
  }
}

resource "aws_ecs_task_definition" "autoscaler" {
  family                   = "${local.name}-autoscaler"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.autoscaler_cpu
  memory                   = var.autoscaler_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["autoscaler"].arn

  volume {
    name = "tmp"
  }

  container_definitions = jsonencode([
    {
      name                   = "autoscaler"
      image                  = "${var.ecr_repository_url}@${var.serving_image_digest}"
      essential              = true
      command                = ["python", "-m", "lab_serving.autoscaler"]
      user                   = "10001:10001"
      readonlyRootFilesystem = true
      environment            = [for name, value in merge(local.container_env["autoscaler"], local.tracing_env) : { name = name, value = value }]
      mountPoints = [
        {
          sourceVolume  = "tmp"
          containerPath = "/tmp"
          readOnly      = false
        },
      ]
      linuxParameters = {
        capabilities = {
          drop = ["ALL"]
        }
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.service["autoscaler"].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "autoscaler"
        }
      }
    },
    local.adot_container["autoscaler"],
  ])

  tags = {
    Name = "${local.name}-autoscaler"
  }
}

# ---------------------------------------------------------------------------
# Services. All three use the task security group, which admits only the
# internal ALB on 8080 and sends only HTTPS to AWS APIs and the ALB tunnel port.
#
# Each service waits for the execution role's policy, so the first tasks can
# pull the image and write logs instead of failing and tripping the circuit
# breaker.
# ---------------------------------------------------------------------------

resource "aws_ecs_service" "admission" {
  name                   = "${local.name}-admission"
  cluster                = var.ecs_cluster_arn
  task_definition        = aws_ecs_task_definition.admission.arn
  desired_count          = var.admission_desired_count
  launch_type            = "FARGATE"
  platform_version       = "LATEST"
  enable_execute_command = var.admission_exec_enabled

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.service_security_group_id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = var.admission_target_group_arn
    container_name   = "admission"
    container_port   = 8080
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  tags = {
    Name = "${local.name}-admission"
  }

  # ECS rejects a service whose target group is not yet attached to a load balancer.
  # 01-platform's admission_target_group_arn output waits for the listener that attaches it.
  depends_on = [aws_iam_role_policy.execution]
}

resource "aws_ecs_service" "worker" {
  name                   = "${local.name}-worker"
  cluster                = var.ecs_cluster_arn
  task_definition        = aws_ecs_task_definition.worker.arn
  desired_count          = var.worker_desired_count
  launch_type            = "FARGATE"
  platform_version       = "LATEST"
  enable_execute_command = false

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.service_security_group_id]
    assign_public_ip = false
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  tags = {
    Name = "${local.name}-worker"
  }

  depends_on = [aws_iam_role_policy.execution]
}

resource "aws_ecs_service" "autoscaler" {
  name                   = "${local.name}-autoscaler"
  cluster                = var.ecs_cluster_arn
  task_definition        = aws_ecs_task_definition.autoscaler.arn
  desired_count          = var.autoscaler_desired_count
  launch_type            = "FARGATE"
  platform_version       = "LATEST"
  enable_execute_command = false

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.service_security_group_id]
    assign_public_ip = false
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  tags = {
    Name = "${local.name}-autoscaler"
  }

  depends_on = [aws_iam_role_policy.execution]
}

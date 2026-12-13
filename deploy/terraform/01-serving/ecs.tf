# ---------------------------------------------------------------------------
# ECS on Fargate: one cluster and one task definition and service each for
# admission, worker and autoscaler. All three run the one serving image, pinned
# by digest, in the private subnets with no public IP.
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
  # Each service's environment. The per-service map carries the deploy/env/aws-*.env
  # values; for admission the fixed values are merged last, so they win.
  container_env = {
    admission = merge(var.admission_env, {
      LAB_HTTP_HOST = "0.0.0.0"
      LAB_HTTP_PORT = "8080"
    })
    worker     = var.worker_env
    autoscaler = var.autoscaler_env
  }
}

resource "aws_ecs_cluster" "serving" {
  #checkov:skip=CKV_AWS_65:Decided: Container Insights off. It is billed per metric, and the ADOT sidecars in observability.tf write service metrics to Amazon Managed Prometheus instead.
  #checkov:skip=CKV_AWS_224:Decided: ECS Exec logging is DEFAULT (the task's own awslogs configuration) with no customer-managed KMS key. Exec sessions already run over the TLS-encrypted SSM channel, and a key would add a monthly charge plus kms:Decrypt on the admission role for a lab stack that lives a few days.
  name = local.name

  setting {
    name  = "containerInsights"
    value = "disabled"
  }

  configuration {
    execute_command_configuration {
      logging = "DEFAULT"
    }
  }

  tags = {
    Name = local.name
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
  cluster                = aws_ecs_cluster.serving.id
  task_definition        = aws_ecs_task_definition.admission.arn
  desired_count          = var.admission_desired_count
  launch_type            = "FARGATE"
  platform_version       = "LATEST"
  enable_execute_command = var.admission_exec_enabled

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.admission.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.admission.arn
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
  depends_on = [aws_lb_listener.http, aws_iam_role_policy.execution]
}

resource "aws_ecs_service" "worker" {
  name                   = "${local.name}-worker"
  cluster                = aws_ecs_cluster.serving.id
  task_definition        = aws_ecs_task_definition.worker.arn
  desired_count          = var.worker_desired_count
  launch_type            = "FARGATE"
  platform_version       = "LATEST"
  enable_execute_command = false

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.admission.id]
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
  cluster                = aws_ecs_cluster.serving.id
  task_definition        = aws_ecs_task_definition.autoscaler.arn
  desired_count          = var.autoscaler_desired_count
  launch_type            = "FARGATE"
  platform_version       = "LATEST"
  enable_execute_command = false

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.admission.id]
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

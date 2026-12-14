# ---------------------------------------------------------------------------
# IAM for the three ECS services. One execution role (image pulls and log
# writes, used by the ECS agent) and one task role per service (used by the
# service's own code). Each task role reaches only what its service touches, so
# a compromised task cannot read another service's data or resize the fleet.
#
# Every grant is an inline policy written with jsonencode: no managed policies,
# no policy attachments. What the collector sidecar needs from the task roles is
# granted in observability.tf; every other grant to these roles is in this file.
# ---------------------------------------------------------------------------

variable "ecr_repository_arn" {
  description = "ARN of the one ECR repository the services' images are pulled from (an output of the base stack's ECR module)."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:ecr:[a-z0-9-]+:[0-9]{12}:repository/[^*]+$", var.ecr_repository_arn))
    error_message = "ecr_repository_arn must be a single ECR repository ARN with no wildcards."
  }
}

variable "bedrock_model_arn" {
  description = "ARN of the one Bedrock model admission and workers may invoke. Required when inference_backend is bedrock; unused for vllm."
  type        = string
  default     = null

  validation {
    condition     = var.inference_backend != "bedrock" || can(regex("^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:[0-9]{0,12}:[a-z-]+/[^*]+$", var.bedrock_model_arn))
    error_message = "bedrock_model_arn must be a single Bedrock model ARN with no wildcards when inference_backend is bedrock."
  }
}

data "aws_caller_identity" "current" {}

locals {
  # Only ECS tasks in this account may assume the roles: the SourceAccount
  # condition stops another account's ECS from using a role it learns the ARN of.
  ecs_tasks_assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
        Action = "sts:AssumeRole"
        Condition = {
          StringEquals = {
            "aws:SourceAccount" = data.aws_caller_identity.current.account_id
          }
        }
      },
    ]
  })

  # Workers write each job's output under jobs/<job_id>/; no object outside jobs/ is reachable.
  job_objects_arn = "${var.results_bucket_arn}/jobs/*"
}

# ---------------------------------------------------------------------------
# Execution role: used by the ECS agent to start a task, never by service code.
# ---------------------------------------------------------------------------

resource "aws_iam_role" "execution" {
  name               = "${local.name}-execution"
  assume_role_policy = local.ecs_tasks_assume_role_policy

  tags = {
    Name = "${local.name}-execution"
  }
}

resource "aws_iam_role_policy" "execution" {
  name = "pull-image-and-write-logs"
  role = aws_iam_role.execution.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # GetAuthorizationToken has no resource-level permissions; AWS accepts only "*".
        # This is the one bare "*" resource in the file, and it carries no other action.
        Sid      = "EcrAuthToken"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = ["*"]
      },
      {
        Sid    = "EcrPullServiceImage"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = [var.ecr_repository_arn]
      },
      {
        Sid    = "WriteServiceLogs"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents",
        ]
        Resource = [
          "${aws_cloudwatch_log_group.service["admission"].arn}:*",
          "${aws_cloudwatch_log_group.service["worker"].arn}:*",
          "${aws_cloudwatch_log_group.service["autoscaler"].arn}:*",
        ]
      },
    ]
  })
}

# ---------------------------------------------------------------------------
# Task roles: one per service, assumed by the service's own code.
# ---------------------------------------------------------------------------

resource "aws_iam_role" "task" {
  for_each = toset(["admission", "worker", "autoscaler"])

  name               = "${local.name}-${each.key}-task"
  assume_role_policy = local.ecs_tasks_assume_role_policy

  tags = {
    Name = "${local.name}-${each.key}-task"
  }
}

# Admission enqueues jobs, and reads, writes and lists their objects.
resource "aws_iam_role_policy" "admission" {
  name = "enqueue-jobs"
  role = aws_iam_role.task["admission"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "SendJobs"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [var.jobs_queue_arn]
      },
      {
        Sid    = "JobObjects"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
        ]
        Resource = [local.job_objects_arn]
      },
      {
        # Admission looks for a job's terminal record before it exists. S3 answers 404 for a
        # missing key only if the caller may list the bucket, and 403 otherwise, which the
        # store raises as an error. No s3:prefix condition, although it looks tighter: only
        # list requests carry that key, so for a GetObject the condition would never match
        # and the missing key would be a 403 again.
        Sid      = "ListResultsBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [var.results_bucket_arn]
      },
    ]
  })
}

# Workers consume jobs (receive, extend visibility, delete on success), and read, write and
# list their objects.
resource "aws_iam_role_policy" "worker" {
  name = "consume-jobs"
  role = aws_iam_role.task["worker"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ConsumeJobs"
        Effect = "Allow"
        Action = [
          "sqs:ChangeMessageVisibility",
          "sqs:DeleteMessage",
          "sqs:GetQueueAttributes",
          "sqs:ReceiveMessage",
        ]
        Resource = [var.jobs_queue_arn]
      },
      {
        Sid    = "JobObjects"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
        ]
        Resource = [local.job_objects_arn]
      },
      {
        # As for admission: the worker looks for a terminal record before it runs a job. No
        # s3:prefix condition here either, or a missing key would be a 403 again.
        Sid      = "ListResultsBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [var.results_bucket_arn]
      },
    ]
  })
}

# The autoscaler only reads queue depth; it never touches messages or objects.
resource "aws_iam_role_policy" "autoscaler" {
  name = "read-queue-depth"
  role = aws_iam_role.task["autoscaler"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadQueueDepth"
        Effect   = "Allow"
        Action   = ["sqs:GetQueueAttributes"]
        Resource = [var.jobs_queue_arn]
      },
    ]
  })
}

# ECS Exec into admission, only when admission_exec_enabled: the SSM agent in the
# task opens its control and data channels. These ssmmessages actions have no
# resource-level permissions, so AWS accepts only "*". Besides the ECR token, this
# is the only bare "*" resource in the file, and it lands on the admission task role only.
resource "aws_iam_role_policy" "admission_exec" {
  count = var.admission_exec_enabled ? 1 : 0

  name = "ecs-exec-channels"
  role = aws_iam_role.task["admission"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "EcsExecChannels"
        Effect = "Allow"
        Action = [
          "ssmmessages:CreateControlChannel",
          "ssmmessages:CreateDataChannel",
          "ssmmessages:OpenControlChannel",
          "ssmmessages:OpenDataChannel",
        ]
        Resource = ["*"]
      },
    ]
  })
}

# ---------------------------------------------------------------------------
# Backend-specific grants. Each exists only when its backend is selected.
# ---------------------------------------------------------------------------

# vllm: the autoscaler resizes the one GPU Auto Scaling group.
resource "aws_iam_role_policy" "autoscaler_scaling" {
  count = var.inference_backend == "vllm" ? 1 : 0

  name = "resize-gpu-asg"
  role = aws_iam_role.task["autoscaler"].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ResizeGpuAsg"
        Effect   = "Allow"
        Action   = ["autoscaling:SetDesiredCapacity"]
        Resource = [var.gpu_asg_arn]
      },
    ]
  })
}

# bedrock: admission and workers stream from the one model. The autoscaler never calls a model.
resource "aws_iam_role_policy" "bedrock" {
  for_each = var.inference_backend == "bedrock" ? toset(["admission", "worker"]) : toset([])

  name = "invoke-bedrock-model"
  role = aws_iam_role.task[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeModel"
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModelWithResponseStream"]
        Resource = [var.bedrock_model_arn]
      },
    ]
  })
}

variable "aws_region" {
  description = "AWS region for the 01-serving stack. Comes from 01-data's output of the same name, so every layer uses one region."
  type        = string
  default     = "us-east-1"
}

variable "ttl" {
  description = "Date (YYYY-MM-DD) after which this stack should be destroyed. Applied as the ttl tag."
  type        = string

  validation {
    condition     = can(regex("^\\d{4}-\\d{2}-\\d{2}$", var.ttl))
    error_message = "ttl must be a date in YYYY-MM-DD form."
  }
}

# ---------------------------------------------------------------------------
# From 01-platform. No defaults here or in the next section, so a plan without
# the handoff stops instead of using a wrong value.
# ---------------------------------------------------------------------------

variable "inference_backend" {
  description = "Which inference backend the workers call: vllm (self-hosted on GPU) or bedrock (managed). Comes from 01-platform's output of the same name."
  type        = string

  validation {
    condition     = contains(["vllm", "bedrock"], var.inference_backend)
    error_message = "inference_backend must be vllm or bedrock."
  }
}

variable "private_subnet_ids" {
  description = "Private subnets for the ECS services. Comes from 01-platform's output of the same name."
  type        = list(string)
}

variable "ecs_cluster_arn" {
  description = "ARN of the ECS cluster the services run on. Comes from 01-platform's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:ecs:[a-z0-9-]+:[0-9]{12}:cluster/[A-Za-z0-9_-]+$", var.ecs_cluster_arn))
    error_message = "ecs_cluster_arn must be a single ECS cluster ARN with no wildcards."
  }
}

variable "service_security_group_id" {
  description = "ID of the security group every service uses. Comes from 01-platform's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^sg-[0-9a-f]{8,17}$", var.service_security_group_id))
    error_message = "service_security_group_id must be sg- followed by 8 to 17 lowercase hex digits."
  }
}

variable "admission_target_group_arn" {
  description = "ARN of the target group the admission service registers its tasks in. Comes from 01-platform's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:targetgroup/[A-Za-z0-9-]+/[0-9a-f]+$", var.admission_target_group_arn))
    error_message = "admission_target_group_arn must be a single target group ARN with no wildcards."
  }
}

variable "gpu_asg_arn" {
  description = "ARN of the GPU Auto Scaling group, the only one the autoscaler may resize. Comes from 01-platform's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:autoscaling:[a-z0-9-]+:[0-9]{12}:autoScalingGroup:[0-9a-f-]+:autoScalingGroupName/[A-Za-z0-9_-]+$", var.gpu_asg_arn))
    error_message = "gpu_asg_arn must be a single Auto Scaling group ARN with no wildcards."
  }
}

# ---------------------------------------------------------------------------
# From 01-data
# ---------------------------------------------------------------------------

variable "jobs_queue_arn" {
  description = "ARN of the jobs queue. Comes from 01-data's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:sqs:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_.-]+$", var.jobs_queue_arn))
    error_message = "jobs_queue_arn must be a single SQS queue ARN with no wildcards."
  }
}

variable "results_bucket_arn" {
  description = "ARN of the results bucket, with no object path. Comes from 01-data's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:s3:::[a-z0-9.-]+$", var.results_bucket_arn))
    error_message = "results_bucket_arn must be a single S3 bucket ARN with no object path or wildcards."
  }
}

variable "prometheus_workspace_arn" {
  description = "ARN of the Prometheus (AMP) workspace the sidecars write to. Comes from 01-data's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:aps:[a-z0-9-]+:[0-9]{12}:workspace/[A-Za-z0-9_-]+$", var.prometheus_workspace_arn))
    error_message = "prometheus_workspace_arn must be a single AMP workspace ARN with no wildcards."
  }
}

variable "prometheus_endpoint" {
  description = "Endpoint of the same workspace, ending in a slash: api/v1/remote_write is added to it. Comes from 01-data's output of the same name."
  type        = string

  validation {
    condition     = can(regex("^https://[^/\\s]+/(\\S*/)?$", var.prometheus_endpoint))
    error_message = "prometheus_endpoint must be an https:// URL ending in a slash."
  }
}

# ---------------------------------------------------------------------------
# ECS services
# ---------------------------------------------------------------------------

variable "ecr_repository_url" {
  description = "URL of the ECR repository holding the serving image (an output of the base stack's ECR module), with no tag or digest."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com(\\.cn)?/[a-z0-9]+([._/-][a-z0-9]+)*$", var.ecr_repository_url))
    error_message = "ecr_repository_url must be an ECR repository URL such as <account-id>.dkr.ecr.<region>.amazonaws.com/<name>, with no tag or digest."
  }
}

variable "serving_image_digest" {
  description = "Digest of the serving image that admission, worker and autoscaler all run. Images are pinned by digest, never by tag."
  type        = string

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.serving_image_digest))
    error_message = "serving_image_digest must be sha256: followed by 64 lowercase hex digits."
  }
}

variable "adot_image_digest" {
  description = "Digest of the AWS Distro for OpenTelemetry (ADOT) collector image, public.ecr.aws/aws-observability/aws-otel-collector, that runs as a sidecar in every task. Images are pinned by digest, never by tag."
  type        = string

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.adot_image_digest))
    error_message = "adot_image_digest must be sha256: followed by 64 lowercase hex digits."
  }
}

variable "enable_tracing" {
  description = "Send traces to X-Ray. When true, the sidecars accept spans over OTLP/HTTP on localhost and export them, the task roles may write trace segments, and the service containers get OTEL_EXPORTER_OTLP_ENDPOINT. X-Ray bills per trace."
  type        = bool
  default     = false
}

variable "admission_exec_enabled" {
  description = "Allow ECS Exec into admission tasks (for the ALB tunnel and debugging). ECS Exec needs a writable root file system, so true also makes the admission container's root writable. Worker and autoscaler never allow Exec."
  type        = bool
  default     = false
}

variable "admission_env" {
  description = "Environment for admission containers: the deploy/env/aws-admission.env values. LAB_HTTP_HOST and LAB_HTTP_PORT are fixed and override any value given here."
  type        = map(string)
  default     = {}
}

variable "worker_env" {
  description = "Environment for worker containers: the deploy/env/aws-worker.env values."
  type        = map(string)
  default     = {}
}

variable "autoscaler_env" {
  description = "Environment for autoscaler containers: the deploy/env/aws-autoscaler.env values."
  type        = map(string)
  default     = {}
}

variable "admission_desired_count" {
  description = "Number of admission tasks."
  type        = number
  default     = 1
}

variable "worker_desired_count" {
  description = "Number of worker tasks."
  type        = number
  default     = 1
}

variable "autoscaler_desired_count" {
  description = "Number of autoscaler tasks."
  type        = number
  default     = 1
}

variable "admission_cpu" {
  description = "Fargate CPU units for one admission task (256 = 0.25 vCPU)."
  type        = number
  default     = 256
}

variable "admission_memory" {
  description = "Memory in MiB for one admission task. Must be a valid Fargate pairing with admission_cpu."
  type        = number
  default     = 512
}

variable "worker_cpu" {
  description = "Fargate CPU units for one worker task (256 = 0.25 vCPU)."
  type        = number
  default     = 256
}

variable "worker_memory" {
  description = "Memory in MiB for one worker task. Must be a valid Fargate pairing with worker_cpu."
  type        = number
  default     = 512
}

variable "autoscaler_cpu" {
  description = "Fargate CPU units for one autoscaler task (256 = 0.25 vCPU)."
  type        = number
  default     = 256
}

variable "autoscaler_memory" {
  description = "Memory in MiB for one autoscaler task. Must be a valid Fargate pairing with autoscaler_cpu."
  type        = number
  default     = 512
}

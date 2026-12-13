variable "aws_region" {
  description = "AWS region for the 01-serving stack. Use the region the base stack runs in."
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

variable "inference_backend" {
  description = "Which inference backend the workers call: vllm (self-hosted on GPU) or bedrock (managed)."
  type        = string

  validation {
    condition     = contains(["vllm", "bedrock"], var.inference_backend)
    error_message = "inference_backend must be vllm or bedrock."
  }
}

variable "vpc_id" {
  description = "VPC to deploy into, from the base stack's outputs. Passed in rather than read from remote state, so this root does not depend on base's state layout."
  type        = string
}

variable "private_subnet_ids" {
  description = "Private subnets for the ECS services and the internal ALB, from the base stack's outputs."
  type        = list(string)
}

variable "max_receive_count" {
  description = "Receives of one job before SQS moves it to the dead-letter queue."
  type        = number
  default     = 3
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

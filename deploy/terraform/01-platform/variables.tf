# The GPU host's own variables are in gpu.tf.

variable "aws_region" {
  description = "AWS region for the 01-platform stack. Comes from 01-data's output of the same name, so every layer uses one region."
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
  description = "Which inference backend the workers call: vllm (self-hosted on GPU) or bedrock (managed). Set here once: the later layers take it from this root's output."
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
  description = "Private subnets for the internal ALB, the GPU instances and the ECS services, from the base stack's outputs. The later layers take them from this root's output."
  type        = list(string)
}

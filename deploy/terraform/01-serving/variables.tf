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

variable "vpc_cidr" {
  description = "CIDR block of the VPC in vpc_id (the base stack's cidr_block). Admission tasks may send HTTPS to it, which is where the interface VPC endpoints live."
  type        = string

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0))
    error_message = "vpc_cidr must be an IPv4 CIDR block, such as 10.40.0.0/16."
  }
}

variable "private_subnet_ids" {
  description = "Private subnets for workers and the internal ALB, from the base stack's outputs."
  type        = list(string)
}

variable "max_receive_count" {
  description = "Receives of one job before SQS moves it to the dead-letter queue."
  type        = number
  default     = 3
}

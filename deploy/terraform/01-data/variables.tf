variable "aws_region" {
  description = "AWS region for every layer of stage 01: the later layers take it from this root's output. Use the region the base stack runs in."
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

variable "max_receive_count" {
  description = "Receives of one job before SQS moves it to the dead-letter queue."
  type        = number
  default     = 3
}

variable "function_name" {
  description = "Name of the Lambda function. Also names the role, topic, rule and log group."
  type        = string
  default     = "ai-systems-lab-ttl-alert"
}

variable "alert_email" {
  description = "Address subscribed to the alert topic. Set only in an uncommitted terraform.tfvars."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "schedule_expression" {
  description = "EventBridge schedule expression that triggers the check."
  type        = string
  default     = "rate(1 day)"
}

variable "project_tag" {
  description = "Value of the `project` tag the handler scans for."
  type        = string
  default     = "ai-systems-lab"
}

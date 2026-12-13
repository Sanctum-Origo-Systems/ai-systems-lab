locals {
  name = "ai-systems-lab-01"
}

data "aws_caller_identity" "current" {}

# The cluster is here and the services are in 01-serving: a release replaces task
# definitions and services, never the cluster.
resource "aws_ecs_cluster" "serving" {
  #checkov:skip=CKV_AWS_65:Decided: Container Insights off. It is billed per metric, and the ADOT sidecars in 01-serving's observability.tf write service metrics to Amazon Managed Prometheus instead.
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

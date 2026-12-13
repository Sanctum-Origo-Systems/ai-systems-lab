# Offline test of the service environments: the mocked AWS provider needs no credentials and
# makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-serving init -backend=false && terraform -chdir=deploy/terraform/01-serving test
#
# One run per backend. In both, each service's map holds one variable of its own and a wrong
# value for every variable that ecs.tf sets for that service. The whole rendered environment
# is compared, so a missing, extra or overridden variable fails.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:111111111111:log-group:/ai-systems-lab-01/service"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::111111111111:role/ai-systems-lab-01-role"
    }
  }

  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/ai-systems-lab-01-service:1"
    }
  }
}

variables {
  ttl                  = "2026-12-31"
  ecr_repository_arn   = "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab/serving"
  ecr_repository_url   = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab/serving"
  serving_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  adot_image_digest    = "sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
  bedrock_model_arn    = "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0"

  # Outputs of 01-platform. Each run sets inference_backend, the last one.
  private_subnet_ids         = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  ecs_cluster_arn            = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
  service_security_group_id  = "sg-0123456789abcdef0"
  admission_target_group_arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
  gpu_asg_arn                = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"
  gpu_asg_name               = "ai-systems-lab-01-gpu"
  gpu_max_size               = 2
  vllm_base_url              = "http://internal-ai-systems-lab-01-admission.example.com:8000"
  served_model_name          = "lab-fictional-chat-7b"
  vllm_max_model_len         = 4096

  # Outputs of 01-data.
  aws_region               = "eu-west-1"
  jobs_queue_arn           = "arn:aws:sqs:eu-west-1:111111111111:ai-systems-lab-01-jobs"
  jobs_queue_url           = "https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs"
  results_bucket_arn       = "arn:aws:s3:::ai-systems-lab-01-results-example"
  results_bucket_name      = "ai-systems-lab-01-results-example"
  prometheus_workspace_arn = "arn:aws:aps:eu-west-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
  prometheus_endpoint      = "https://aps-workspaces.eu-west-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
}

run "vllm_environments" {
  command = apply

  variables {
    inference_backend = "vllm"

    admission_env = {
      LAB_LOG_LEVEL            = "DEBUG"
      LAB_SERVICE_NAME         = "wrong"
      LAB_HTTP_HOST            = "wrong"
      LAB_HTTP_PORT            = "wrong"
      LAB_AWS_REGION           = "wrong"
      LAB_INFERENCE_BACKEND    = "wrong"
      LAB_QUEUE_BACKEND        = "wrong"
      LAB_JOB_QUEUE_URL        = "wrong"
      LAB_OBJECT_STORE_BACKEND = "wrong"
      LAB_RESULTS_BUCKET       = "wrong"
      LAB_VLLM_BASE_URL        = "wrong"
      LAB_VLLM_MODEL           = "wrong"
      LAB_VLLM_MAX_MODEL_LEN   = "wrong"
    }

    worker_env = {
      LAB_LOG_LEVEL            = "INFO"
      LAB_SERVICE_NAME         = "wrong"
      LAB_AWS_REGION           = "wrong"
      LAB_INFERENCE_BACKEND    = "wrong"
      LAB_QUEUE_BACKEND        = "wrong"
      LAB_JOB_QUEUE_URL        = "wrong"
      LAB_OBJECT_STORE_BACKEND = "wrong"
      LAB_RESULTS_BUCKET       = "wrong"
      LAB_VLLM_BASE_URL        = "wrong"
      LAB_VLLM_MODEL           = "wrong"
      LAB_VLLM_MAX_MODEL_LEN   = "wrong"
    }

    autoscaler_env = {
      LAB_LOG_LEVEL               = "WARNING"
      LAB_SERVICE_NAME            = "wrong"
      LAB_AWS_REGION              = "wrong"
      LAB_INFERENCE_BACKEND       = "wrong"
      LAB_QUEUE_BACKEND           = "wrong"
      LAB_JOB_QUEUE_URL           = "wrong"
      LAB_VLLM_BASE_URL           = "wrong"
      LAB_VLLM_MODEL              = "wrong"
      LAB_VLLM_MAX_MODEL_LEN      = "wrong"
      LAB_AUTOSCALER_ACTUATOR     = "wrong"
      LAB_ASG_NAME                = "wrong"
      LAB_AUTOSCALER_MAX_REPLICAS = "wrong"
    }
  }

  assert {
    condition = join("\n", [for entry in jsondecode(aws_ecs_task_definition.admission.container_definitions)[0].environment : "${entry.name}=${entry.value}"]) == join("\n", [
      "LAB_AWS_REGION=eu-west-1",
      "LAB_HTTP_HOST=0.0.0.0",
      "LAB_HTTP_PORT=8080",
      "LAB_INFERENCE_BACKEND=vllm",
      "LAB_JOB_QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs",
      "LAB_LOG_LEVEL=DEBUG",
      "LAB_OBJECT_STORE_BACKEND=s3",
      "LAB_QUEUE_BACKEND=sqs",
      "LAB_RESULTS_BUCKET=ai-systems-lab-01-results-example",
      "LAB_SERVICE_NAME=admission",
      "LAB_VLLM_BASE_URL=http://internal-ai-systems-lab-01-admission.example.com:8000",
      "LAB_VLLM_MAX_MODEL_LEN=4096",
      "LAB_VLLM_MODEL=lab-fictional-chat-7b",
    ])
    error_message = "With vllm, admission's environment must be exactly the fixed values plus its own map."
  }

  assert {
    condition = join("\n", [for entry in jsondecode(aws_ecs_task_definition.worker.container_definitions)[0].environment : "${entry.name}=${entry.value}"]) == join("\n", [
      "LAB_AWS_REGION=eu-west-1",
      "LAB_INFERENCE_BACKEND=vllm",
      "LAB_JOB_QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs",
      "LAB_LOG_LEVEL=INFO",
      "LAB_OBJECT_STORE_BACKEND=s3",
      "LAB_QUEUE_BACKEND=sqs",
      "LAB_RESULTS_BUCKET=ai-systems-lab-01-results-example",
      "LAB_SERVICE_NAME=worker",
      "LAB_VLLM_BASE_URL=http://internal-ai-systems-lab-01-admission.example.com:8000",
      "LAB_VLLM_MAX_MODEL_LEN=4096",
      "LAB_VLLM_MODEL=lab-fictional-chat-7b",
    ])
    error_message = "With vllm, the worker's environment must be exactly the fixed values plus its own map."
  }

  assert {
    condition = join("\n", [for entry in jsondecode(aws_ecs_task_definition.autoscaler.container_definitions)[0].environment : "${entry.name}=${entry.value}"]) == join("\n", [
      "LAB_ASG_NAME=ai-systems-lab-01-gpu",
      "LAB_AUTOSCALER_ACTUATOR=asg",
      "LAB_AUTOSCALER_MAX_REPLICAS=2",
      "LAB_AWS_REGION=eu-west-1",
      "LAB_INFERENCE_BACKEND=vllm",
      "LAB_JOB_QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs",
      "LAB_LOG_LEVEL=WARNING",
      "LAB_QUEUE_BACKEND=sqs",
      "LAB_SERVICE_NAME=autoscaler",
      "LAB_VLLM_BASE_URL=http://internal-ai-systems-lab-01-admission.example.com:8000",
      "LAB_VLLM_MAX_MODEL_LEN=4096",
      "LAB_VLLM_MODEL=lab-fictional-chat-7b",
    ])
    error_message = "With vllm, the autoscaler's environment must be exactly the fixed values plus its own map."
  }
}

# LAB_BEDROCK_MODEL_ID comes from the maps: no output of an earlier layer holds it.
run "bedrock_environments" {
  command = apply

  variables {
    inference_backend = "bedrock"

    admission_env = {
      LAB_BEDROCK_MODEL_ID     = "example.text-model-v1:0"
      LAB_SERVICE_NAME         = "wrong"
      LAB_HTTP_HOST            = "wrong"
      LAB_HTTP_PORT            = "wrong"
      LAB_AWS_REGION           = "wrong"
      LAB_INFERENCE_BACKEND    = "wrong"
      LAB_QUEUE_BACKEND        = "wrong"
      LAB_JOB_QUEUE_URL        = "wrong"
      LAB_OBJECT_STORE_BACKEND = "wrong"
      LAB_RESULTS_BUCKET       = "wrong"
    }

    worker_env = {
      LAB_BEDROCK_MODEL_ID     = "example.text-model-v1:0"
      LAB_SERVICE_NAME         = "wrong"
      LAB_AWS_REGION           = "wrong"
      LAB_INFERENCE_BACKEND    = "wrong"
      LAB_QUEUE_BACKEND        = "wrong"
      LAB_JOB_QUEUE_URL        = "wrong"
      LAB_OBJECT_STORE_BACKEND = "wrong"
      LAB_RESULTS_BUCKET       = "wrong"
    }

    autoscaler_env = {
      LAB_BEDROCK_MODEL_ID    = "example.text-model-v1:0"
      LAB_SERVICE_NAME        = "wrong"
      LAB_AWS_REGION          = "wrong"
      LAB_INFERENCE_BACKEND   = "wrong"
      LAB_QUEUE_BACKEND       = "wrong"
      LAB_JOB_QUEUE_URL       = "wrong"
      LAB_AUTOSCALER_ACTUATOR = "wrong"
    }
  }

  assert {
    condition = join("\n", [for entry in jsondecode(aws_ecs_task_definition.admission.container_definitions)[0].environment : "${entry.name}=${entry.value}"]) == join("\n", [
      "LAB_AWS_REGION=eu-west-1",
      "LAB_BEDROCK_MODEL_ID=example.text-model-v1:0",
      "LAB_HTTP_HOST=0.0.0.0",
      "LAB_HTTP_PORT=8080",
      "LAB_INFERENCE_BACKEND=bedrock",
      "LAB_JOB_QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs",
      "LAB_OBJECT_STORE_BACKEND=s3",
      "LAB_QUEUE_BACKEND=sqs",
      "LAB_RESULTS_BUCKET=ai-systems-lab-01-results-example",
      "LAB_SERVICE_NAME=admission",
    ])
    error_message = "With bedrock, admission's environment must be exactly the fixed values plus its own map."
  }

  assert {
    condition = join("\n", [for entry in jsondecode(aws_ecs_task_definition.worker.container_definitions)[0].environment : "${entry.name}=${entry.value}"]) == join("\n", [
      "LAB_AWS_REGION=eu-west-1",
      "LAB_BEDROCK_MODEL_ID=example.text-model-v1:0",
      "LAB_INFERENCE_BACKEND=bedrock",
      "LAB_JOB_QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs",
      "LAB_OBJECT_STORE_BACKEND=s3",
      "LAB_QUEUE_BACKEND=sqs",
      "LAB_RESULTS_BUCKET=ai-systems-lab-01-results-example",
      "LAB_SERVICE_NAME=worker",
    ])
    error_message = "With bedrock, the worker's environment must be exactly the fixed values plus its own map."
  }

  assert {
    condition = join("\n", [for entry in jsondecode(aws_ecs_task_definition.autoscaler.container_definitions)[0].environment : "${entry.name}=${entry.value}"]) == join("\n", [
      "LAB_AUTOSCALER_ACTUATOR=dry_run",
      "LAB_AWS_REGION=eu-west-1",
      "LAB_BEDROCK_MODEL_ID=example.text-model-v1:0",
      "LAB_INFERENCE_BACKEND=bedrock",
      "LAB_JOB_QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs",
      "LAB_QUEUE_BACKEND=sqs",
      "LAB_SERVICE_NAME=autoscaler",
    ])
    error_message = "With bedrock, the autoscaler's environment must be exactly the fixed values plus its own map."
  }
}

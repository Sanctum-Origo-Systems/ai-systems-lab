# Offline metrics and tracing test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-serving init -backend=false && terraform -chdir=deploy/terraform/01-serving test
#
# The first two runs apply the root against the mock, with tracing off and on, and check the
# rendered sidecar containers, their decoded collector configs and the task role policies.
# No real collector reads the config here.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  mock_resource "aws_prometheus_workspace" {
    defaults = {
      arn                 = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
      prometheus_endpoint = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
    }
  }

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
    }
  }

  mock_resource "aws_s3_bucket" {
    defaults = {
      arn = "arn:aws:s3:::ai-systems-lab-01-results-example"
    }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:111111111111:log-group:/ai-systems-lab-01/service"
    }
  }

  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:loadbalancer/app/ai-systems-lab-01-admission/0123456789abcdef"
    }
  }

  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:111111111111:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::111111111111:role/ai-systems-lab-01-role"
    }
  }

  mock_resource "aws_ecs_cluster" {
    defaults = {
      arn = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
    }
  }

  mock_resource "aws_ecs_task_definition" {
    defaults = {
      arn = "arn:aws:ecs:us-east-1:111111111111:task-definition/ai-systems-lab-01-service:1"
    }
  }

  # An Auto Scaling group that uses the template validates its ID.
  mock_resource "aws_launch_template" {
    defaults = {
      id = "lt-0123456789abcdef0"
    }
  }
}

variables {
  ttl                  = "2026-12-31"
  inference_backend    = "bedrock"
  vpc_id               = "vpc-0123456789abcdef0"
  private_subnet_ids   = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  ecr_repository_arn   = "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab-01"
  ecr_repository_url   = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01"
  serving_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  bedrock_model_arn    = "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0"
  adot_image_digest    = "sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

  # One value per service, to show that tracing leaves the rest of the environment alone.
  admission_env  = { LAB_LOG_LEVEL = "INFO" }
  worker_env     = { LAB_LOG_LEVEL = "INFO" }
  autoscaler_env = { LAB_LOG_LEVEL = "INFO" }

  # Required by gpu.tf, whichever backend is selected.
  gpu_ami_id              = "ami-0123456789abcdef0"
  vllm_ecr_repository_url = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lab/vllm"
  vllm_ecr_repository_arn = "arn:aws:ecr:us-east-1:111111111111:repository/lab/vllm"
  vllm_image_digest       = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  weights_bucket_name     = "example-lab-weights"
  weights_prefix          = "models/lab-fictional-chat-7b"
  model_revision          = "0123456789abcdef0123456789abcdef01234567"
  served_model_name       = "lab-fictional-chat-7b"
}

run "tracing_off_by_default" {
  command = apply

  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      join(",", [for container in jsondecode(definition) : container.name]) == "${service},adot"
    ])
    error_message = "Every task must have its service container first, then the sidecar, and no third container."
  }

  # Everything but the environment. The exact key set also rules out mounts, ports and secrets.
  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      { for key, value in jsondecode(definition)[1] : key => value if key != "environment" } == {
        name                   = "adot"
        image                  = "public.ecr.aws/aws-observability/aws-otel-collector@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
        essential              = false
        cpu                    = 32
        memoryReservation      = 64
        memory                 = 160
        user                   = "4317:4317"
        readonlyRootFilesystem = true
        linuxParameters        = { capabilities = { drop = ["ALL"] } }
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            "awslogs-group"         = "/ai-systems-lab-01/${service}"
            "awslogs-region"        = "us-east-1"
            "awslogs-stream-prefix" = "adot"
          }
        }
      }
    ])
    error_message = "The sidecar container must be exactly as specified in every task."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      join(",", [for entry in jsondecode(definition)[1].environment : entry.name]) == "AOT_CONFIG_CONTENT"
    ])
    error_message = "The sidecar's only environment variable must be AOT_CONFIG_CONTENT."
  }

  # The whole decoded config, so anything extra, such as otlp, awsxray or traces, fails too.
  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      yamldecode(jsondecode(definition)[1].environment[0].value).receivers == {
        prometheus = {
          config = {
            scrape_configs = [
              {
                job_name        = service
                metrics_path    = "/metrics"
                scrape_interval = "60s"
                static_configs  = [{ targets = [service == "admission" ? "localhost:8080" : "localhost:9100"] }]
              },
            ]
          }
        }
      }
    ])
    error_message = "With tracing off the only receiver must scrape the service's own localhost port every 60 s."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      yamldecode(jsondecode(definition)[1].environment[0].value).processors == {
        memory_limiter = {
          check_interval = "1s"
          limit_mib      = 120
        }
        resourcedetection = {
          detectors = ["ecs"]
          ecs = {
            resource_attributes = {
              "aws.ecs.cluster.arn"     = { enabled = false }
              "aws.ecs.launchtype"      = { enabled = false }
              "aws.ecs.task.arn"        = { enabled = false }
              "aws.ecs.task.family"     = { enabled = false }
              "aws.ecs.task.id"         = { enabled = true }
              "aws.ecs.task.revision"   = { enabled = false }
              "aws.log.group.arns"      = { enabled = false }
              "aws.log.group.names"     = { enabled = false }
              "aws.log.stream.arns"     = { enabled = false }
              "aws.log.stream.names"    = { enabled = false }
              "cloud.account.id"        = { enabled = false }
              "cloud.availability_zone" = { enabled = false }
              "cloud.platform"          = { enabled = false }
              "cloud.provider"          = { enabled = false }
              "cloud.region"            = { enabled = false }
            }
          }
        }
        batch = {}
      }
    ])
    error_message = "The processors must limit memory, keep only the ECS task id and batch."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      yamldecode(jsondecode(definition)[1].environment[0].value).exporters == {
        prometheusremotewrite = {
          endpoint                         = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/api/v1/remote_write"
          auth                             = { authenticator = "sigv4auth" }
          resource_to_telemetry_conversion = { enabled = true }
        }
      }
    ])
    error_message = "With tracing off the only exporter must be the signed remote write to the workspace."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      yamldecode(jsondecode(definition)[1].environment[0].value).extensions == {
        sigv4auth = {
          region  = "us-east-1"
          service = "aps"
        }
      }
    ])
    error_message = "The only extension must be sigv4auth for the aps service in the stack's region."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      yamldecode(jsondecode(definition)[1].environment[0].value).service == {
        extensions = ["sigv4auth"]
        pipelines = {
          metrics = {
            receivers  = ["prometheus"]
            processors = ["memory_limiter", "resourcedetection", "batch"]
            exporters  = ["prometheusremotewrite"]
          }
        }
      }
    ])
    error_message = "With tracing off the collector must run the metrics pipeline only."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      length(regexall("otlp|awsxray|traces", jsondecode(definition)[1].environment[0].value)) == 0
    ])
    error_message = "With tracing off no collector config may mention otlp, awsxray or traces."
  }

  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      join(",", [for entry in jsondecode(definition)[0].environment : "${entry.name}=${entry.value}"]) == (
        service == "admission" ? "LAB_HTTP_HOST=0.0.0.0,LAB_HTTP_PORT=8080,LAB_LOG_LEVEL=INFO" : "LAB_LOG_LEVEL=INFO"
      )
    ])
    error_message = "With tracing off the service environments must hold no OTLP endpoint."
  }

  assert {
    condition = (
      join(",", keys(aws_iam_role_policy.write_metrics)) == "admission,autoscaler,worker" &&
      alltrue([
        for service, policy in aws_iam_role_policy.write_metrics :
        policy.name == "write-metrics" &&
        policy.role == aws_iam_role.task[service].id &&
        length(jsondecode(policy.policy).Statement) == 1 &&
        jsondecode(policy.policy).Statement[0].Effect == "Allow" &&
        jsondecode(policy.policy).Statement[0].Action == ["aps:RemoteWrite"] &&
        jsondecode(policy.policy).Statement[0].Resource == [aws_prometheus_workspace.serving.arn]
      ])
    )
    error_message = "Each task role must get aps:RemoteWrite on the workspace's ARN only."
  }

  assert {
    condition     = length(aws_iam_role_policy.write_traces) == 0
    error_message = "With tracing off no X-Ray policy may exist."
  }

  assert {
    condition     = output.amp_query_endpoint == "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef"
    error_message = "amp_query_endpoint must be the workspace's base URL."
  }
}

run "tracing_on" {
  command = apply

  variables {
    enable_tracing = true
  }

  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      join(",", [for container in jsondecode(definition) : container.name]) == "${service},adot"
    ])
    error_message = "Tracing must not add a container or change the order."
  }

  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      yamldecode(jsondecode(definition)[1].environment[0].value).receivers == {
        otlp = { protocols = { http = { endpoint = "localhost:4318" } } }
        prometheus = {
          config = {
            scrape_configs = [
              {
                job_name        = service
                metrics_path    = "/metrics"
                scrape_interval = "60s"
                static_configs  = [{ targets = [service == "admission" ? "localhost:8080" : "localhost:9100"] }]
              },
            ]
          }
        }
      }
    ])
    error_message = "Tracing must add one OTLP receiver, HTTP only, on localhost:4318."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      yamldecode(jsondecode(definition)[1].environment[0].value).exporters == {
        awsxray = { region = "us-east-1" }
        prometheusremotewrite = {
          endpoint                         = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/api/v1/remote_write"
          auth                             = { authenticator = "sigv4auth" }
          resource_to_telemetry_conversion = { enabled = true }
        }
      }
    ])
    error_message = "Tracing must add the X-Ray exporter with its region and leave the remote write alone."
  }

  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      yamldecode(jsondecode(definition)[1].environment[0].value).service == {
        extensions = ["sigv4auth"]
        pipelines = {
          metrics = {
            receivers  = ["prometheus"]
            processors = ["memory_limiter", "resourcedetection", "batch"]
            exporters  = ["prometheusremotewrite"]
          }
          traces = {
            receivers  = ["otlp"]
            processors = ["memory_limiter", "batch"]
            exporters  = ["awsxray"]
          }
        }
      }
    ])
    error_message = "Tracing must add one traces pipeline, from OTLP to X-Ray."
  }

  # With the checks above, this proves the pipelines name only components that exist.
  assert {
    condition = alltrue([
      for definition in [
        aws_ecs_task_definition.admission.container_definitions,
        aws_ecs_task_definition.worker.container_definitions,
        aws_ecs_task_definition.autoscaler.container_definitions,
      ] :
      join(",", keys(yamldecode(jsondecode(definition)[1].environment[0].value).processors)) == "batch,memory_limiter,resourcedetection" &&
      join(",", keys(yamldecode(jsondecode(definition)[1].environment[0].value).extensions)) == "sigv4auth"
    ])
    error_message = "Tracing must not change the processors or extensions."
  }

  assert {
    condition = alltrue([
      for service, definition in {
        admission  = aws_ecs_task_definition.admission.container_definitions
        worker     = aws_ecs_task_definition.worker.container_definitions
        autoscaler = aws_ecs_task_definition.autoscaler.container_definitions
      } :
      join(",", [for entry in jsondecode(definition)[0].environment : "${entry.name}=${entry.value}"]) == join(",", [
        service == "admission" ? "LAB_HTTP_HOST=0.0.0.0,LAB_HTTP_PORT=8080,LAB_LOG_LEVEL=INFO" : "LAB_LOG_LEVEL=INFO",
        "OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318",
      ])
    ])
    error_message = "Tracing must add only OTEL_EXPORTER_OTLP_ENDPOINT to the service environments."
  }

  assert {
    condition = (
      join(",", keys(aws_iam_role_policy.write_traces)) == "admission,autoscaler,worker" &&
      alltrue([
        for service, policy in aws_iam_role_policy.write_traces :
        policy.role == aws_iam_role.task[service].id &&
        length(jsondecode(policy.policy).Statement) == 1 &&
        jsondecode(policy.policy).Statement[0].Effect == "Allow" &&
        jsondecode(policy.policy).Statement[0].Action == ["xray:PutTraceSegments"] &&
        jsondecode(policy.policy).Statement[0].Resource == ["*"]
      ])
    )
    error_message = "With tracing on each task role must get xray:PutTraceSegments and nothing else."
  }

  assert {
    condition = alltrue([
      for policy in aws_iam_role_policy.write_metrics :
      jsondecode(policy.policy).Statement[0].Action == ["aps:RemoteWrite"] &&
      jsondecode(policy.policy).Statement[0].Resource == [aws_prometheus_workspace.serving.arn]
    ])
    error_message = "Tracing must not change the metrics grant."
  }
}

run "adot_image_digest_refuses_a_tag" {
  command = plan

  variables {
    adot_image_digest = "latest"
  }

  expect_failures = [var.adot_image_digest]
}

run "adot_image_digest_refuses_63_hex_digits" {
  command = plan

  variables {
    adot_image_digest = "sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba987654321"
  }

  expect_failures = [var.adot_image_digest]
}

run "adot_image_digest_refuses_a_non_hex_digit" {
  command = plan

  variables {
    adot_image_digest = "sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba987654321g"
  }

  expect_failures = [var.adot_image_digest]
}

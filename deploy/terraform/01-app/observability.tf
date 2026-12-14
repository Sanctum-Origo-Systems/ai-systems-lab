# ---------------------------------------------------------------------------
# Metrics and opt-in tracing. An ADOT collector sidecar in every task scrapes
# its service over localhost and writes to one Amazon Managed Service for
# Prometheus (AMP) workspace, which 01-data creates. With the vllm backend the
# autoscaler's collector also scrapes vLLM. With enable_tracing the sidecar also
# takes the service's spans over OTLP/HTTP and sends them to X-Ray; with it off,
# the default, no receiver, exporter, permission or environment variable for
# tracing exists.
#
# The sidecar fits inside the existing task sizes, so it adds no Fargate cost,
# but the service shares its task's memory with it. It is not essential: losing
# metrics never stops a service.
#
# Cost: the workspace has no charge of its own. AWS bills per sample ingested,
# stored and queried. At one scrape every 60 s, with one task per service, that
# is on the order of ten million samples a month, about a dollar. vLLM's metrics,
# every 15 s, come on top while a GPU server runs. X-Ray bills per trace and is
# off by default.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Sidecar configuration, one per service.
# ---------------------------------------------------------------------------

locals {
  # The port each service serves /metrics on.
  metrics_ports = {
    admission  = 8080
    worker     = 9100
    autoscaler = 9100
  }

  # Merged into every service container's environment in ecs.tf.
  tracing_env = var.enable_tracing ? { OTEL_EXPORTER_OTLP_ENDPOINT = "http://localhost:4318" } : {}

  adot_config = {
    for service, port in local.metrics_ports : service => {
      receivers = merge(
        {
          prometheus = {
            config = {
              scrape_configs = concat(
                [
                  {
                    job_name        = service
                    metrics_path    = "/metrics"
                    scrape_interval = "60s"
                    static_configs  = [{ targets = ["localhost:${port}"] }]
                  },
                ],
                # vLLM's own metrics, through the load balancer. Only the autoscaler's collector
                # takes them, because one autoscaler task runs: every further task that scraped
                # vLLM would write the same series again. The job has the name it has in the local
                # Prometheus. While no GPU server runs the scrape fails and up{job="vllm"} is 0,
                # which is normal.
                service == "autoscaler" && var.inference_backend == "vllm" ? [
                  {
                    job_name        = "vllm"
                    metrics_path    = "/metrics"
                    scrape_interval = "15s"
                    static_configs  = [{ targets = [trimprefix(var.vllm_base_url, "http://")] }]
                  },
                ] : [],
              )
            }
          }
        },
        var.enable_tracing ? {
          otlp = { protocols = { http = { endpoint = "localhost:4318" } } }
        } : {},
      )

      processors = {
        memory_limiter = {
          check_interval = "1s"
          limit_mib      = 120
        }
        # Every task scrapes its service on localhost, so two tasks of one service would write
        # the same series. The task id tells them apart. The detector's other attributes are the
        # same for a whole service or not useful as labels, so they stay off.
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

      exporters = merge(
        {
          prometheusremotewrite = {
            endpoint = "${var.prometheus_endpoint}api/v1/remote_write"
            auth     = { authenticator = "sigv4auth" }
            # Turns the task id, a resource attribute, into a label.
            resource_to_telemetry_conversion = { enabled = true }
          }
        },
        var.enable_tracing ? {
          awsxray = { region = var.aws_region }
        } : {},
      )

      extensions = {
        sigv4auth = {
          region  = var.aws_region
          service = "aps"
        }
      }

      service = {
        extensions = ["sigv4auth"]
        pipelines = merge(
          {
            metrics = {
              receivers  = ["prometheus"]
              processors = ["memory_limiter", "resourcedetection", "batch"]
              exporters  = ["prometheusremotewrite"]
            }
          },
          var.enable_tracing ? {
            traces = {
              receivers  = ["otlp"]
              processors = ["memory_limiter", "batch"]
              exporters  = ["awsxray"]
            }
          } : {},
        )
      }
    }
  }

  # The sidecar container, added after the service's own container in ecs.tf. The collector
  # reads AOT_CONFIG_CONTENT instead of its config file. The config holds no secret.
  adot_container = {
    for service, config in local.adot_config : service => {
      name                   = "adot"
      image                  = "public.ecr.aws/aws-observability/aws-otel-collector@${var.adot_image_digest}"
      essential              = false
      cpu                    = 32
      memoryReservation      = 64
      memory                 = 160
      user                   = "4317:4317"
      readonlyRootFilesystem = true
      environment            = [{ name = "AOT_CONFIG_CONTENT", value = yamlencode(config) }]
      linuxParameters = {
        capabilities = {
          drop = ["ALL"]
        }
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.service[service].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "adot"
        }
      }
    }
  }
}

# ---------------------------------------------------------------------------
# Permissions. The sidecar uses its task's role, so each task role may write to
# the one workspace and, only with enable_tracing, send trace segments.
# ---------------------------------------------------------------------------

resource "aws_iam_role_policy" "write_metrics" {
  for_each = toset(["admission", "worker", "autoscaler"])

  name = "write-metrics"
  role = aws_iam_role.task[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteMetrics"
        Effect   = "Allow"
        Action   = ["aps:RemoteWrite"]
        Resource = [var.prometheus_workspace_arn]
      },
    ]
  })
}

# PutTraceSegments has no resource-level permissions; AWS accepts only "*". The exporter's
# own telemetry is off and sampling is decided in the service, so no other action is needed.
resource "aws_iam_role_policy" "write_traces" {
  for_each = var.enable_tracing ? toset(["admission", "worker", "autoscaler"]) : toset([])

  name = "write-traces"
  role = aws_iam_role.task[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteTraces"
        Effect   = "Allow"
        Action   = ["xray:PutTraceSegments"]
        Resource = ["*"]
      },
    ]
  })
}

# ---------------------------------------------------------------------------
# GPU instance for self-hosted vLLM: its inputs, IAM role, launch template, Auto
# Scaling group, target group and security group. First boot runs
# templates/vllm-user-data.sh.tftpl, which copies the weights to the
# instance-store disk and starts the digest-pinned container.
#
# The Auto Scaling group starts at zero instances by default. The autoscaler
# service sets the count from then on, and the services reach vLLM only through
# the internal load balancer's port 8000 listener in alb.tf.
#
# templatefile() quotes nothing, so every string below that reaches the script
# is validated against a pattern with no quotes, spaces or shell metacharacters.
# ---------------------------------------------------------------------------

variable "gpu_instance_type" {
  description = "Instance type for the vLLM host. It needs an NVIDIA GPU and an instance-store NVMe disk, which holds the weights."
  type        = string
  default     = "g6.xlarge"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*\\.[a-z0-9-]+$", var.gpu_instance_type))
    error_message = "gpu_instance_type must be one instance type such as g6.xlarge."
  }
}

variable "gpu_ami_id" {
  description = "AMI for the vLLM host. It must contain Docker, the NVIDIA driver and container toolkit, and AWS CLI v2: first boot installs nothing. Its root device must be /dev/xvda, as on Amazon Linux 2023, so the launch template's root volume settings apply to it."
  type        = string

  validation {
    condition     = can(regex("^ami-[0-9a-f]{8,17}$", var.gpu_ami_id))
    error_message = "gpu_ami_id must be ami- followed by 8 to 17 lowercase hex digits."
  }
}

variable "gpu_root_volume_gb" {
  description = "Size in GiB of the encrypted root volume, which holds the operating system and the vLLM image. The weights go to the instance-store disk."
  type        = number
  default     = 100

  validation {
    condition     = var.gpu_root_volume_gb >= 75 && floor(var.gpu_root_volume_gb) == var.gpu_root_volume_gb
    error_message = "gpu_root_volume_gb must be a whole number of at least 75."
  }
}

variable "vllm_ecr_repository_url" {
  description = "URL of the ECR repository holding the vLLM image, with no tag or digest."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com(\\.cn)?/[a-z0-9]+([._/-][a-z0-9]+)*$", var.vllm_ecr_repository_url))
    error_message = "vllm_ecr_repository_url must be an ECR repository URL with no tag or digest."
  }
}

variable "vllm_ecr_repository_arn" {
  description = "ARN of the same vLLM repository. The GPU instance role's image pull is scoped to it."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:ecr:[a-z0-9-]+:[0-9]{12}:repository/[a-z0-9]+([._/-][a-z0-9]+)*$", var.vllm_ecr_repository_arn))
    error_message = "vllm_ecr_repository_arn must be a single ECR repository ARN with no wildcards, tag or digest."
  }
}

variable "vllm_image_digest" {
  description = "Digest of the vLLM image. Images are pinned by digest, never by tag."
  type        = string

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.vllm_image_digest))
    error_message = "vllm_image_digest must be sha256: followed by 64 lowercase hex digits."
  }
}

variable "weights_bucket_name" {
  description = "S3 bucket holding the model weights."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.weights_bucket_name))
    error_message = "weights_bucket_name must be a bucket name (3 to 63 lowercase letters, digits, dots and hyphens), not a URI or ARN."
  }
}

variable "weights_prefix" {
  description = "Key prefix of the model in the weights bucket. The files sit under <weights_prefix>/<model_revision>/, next to their SHA256SUMS manifest."
  type        = string

  # Every dot or slash sits between two name characters, so '..', '//' and a leading or
  # trailing slash cannot match.
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]+([./][A-Za-z0-9_-]+)*$", var.weights_prefix))
    error_message = "weights_prefix must be a key prefix such as models/example, with no leading or trailing slash and no '..'."
  }
}

variable "model_revision" {
  description = "Model revision to serve, as a full commit hash. Models are pinned by revision, never by branch or tag."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.model_revision))
    error_message = "model_revision must be 40 lowercase hex digits."
  }
}

variable "served_model_name" {
  description = "Model name vLLM answers to. Requests must use the same name."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9._/-]+$", var.served_model_name))
    error_message = "served_model_name may hold only letters, digits, dots, underscores, slashes and hyphens."
  }
}

variable "vllm_max_model_len" {
  description = "Longest sequence (prompt plus output, in tokens) vLLM accepts. A larger value needs more GPU memory for the KV cache."
  type        = number
  default     = 8192

  validation {
    condition     = var.vllm_max_model_len >= 1 && floor(var.vllm_max_model_len) == var.vllm_max_model_len
    error_message = "vllm_max_model_len must be a whole number of at least 1."
  }
}

variable "vllm_max_num_seqs" {
  description = "The most requests vLLM runs at once. More need more GPU memory. The admission cap in 01-app's admission_env has to follow it."
  type        = number
  default     = 8

  validation {
    condition     = var.vllm_max_num_seqs >= 1 && var.vllm_max_num_seqs <= 256 && floor(var.vllm_max_num_seqs) == var.vllm_max_num_seqs
    error_message = "vllm_max_num_seqs must be a whole number from 1 to 256."
  }
}

variable "vllm_max_num_batched_tokens" {
  description = "The most tokens vLLM processes in one step, over all running requests. A larger value needs more GPU memory."
  type        = number
  default     = 2048

  validation {
    condition     = var.vllm_max_num_batched_tokens >= 512 && var.vllm_max_num_batched_tokens <= 32768 && floor(var.vllm_max_num_batched_tokens) == var.vllm_max_num_batched_tokens
    error_message = "vllm_max_num_batched_tokens must be a whole number from 512 to 32768."
  }
}

variable "vllm_gpu_memory_utilization" {
  description = "Share of the GPU's memory vLLM may take for the weights, the KV cache and its working memory."
  type        = number
  default     = 0.92

  validation {
    condition     = var.vllm_gpu_memory_utilization >= 0.5 && var.vllm_gpu_memory_utilization <= 0.95
    error_message = "vllm_gpu_memory_utilization must be a number from 0.5 to 0.95."
  }
}

variable "vllm_extra_args" {
  description = "More vllm serve arguments, each written as --name or --name=value. The defaults suit a model that can read images and think: they leave the image encoder out and turn thinking off. Use [] for a model that can do neither."
  type        = list(string)
  default     = ["--language-model-only", "--default-chat-template-kwargs.enable_thinking=false"]

  validation {
    condition     = alltrue([for arg in var.vllm_extra_args : can(regex("^--[a-z0-9][a-z0-9._-]*(=[A-Za-z0-9._/-]+)?$", arg))])
    error_message = "Each entry of vllm_extra_args must be --name or --name=value, with no spaces, quotes or shell characters."
  }

  # A command line parser may also take underscores for hyphens, or the start of a name for
  # the whole (Python's argparse does), so --max_num_seqs and --max-num-s are refused too.
  validation {
    condition = alltrue([
      for arg in var.vllm_extra_args : !anytrue([
        for taken in [
          "--gpu-memory-utilization",
          "--max-model-len",
          "--max-num-batched-tokens",
          "--max-num-seqs",
          "--port",
          "--revision",
          "--served-model-name",
        ] : startswith(taken, replace(split("=", arg)[0], "_", "-"))
      ])
    ])
    error_message = "vllm_extra_args may not set the port or an argument that has its own variable."
  }
}

variable "gpu_max_size" {
  description = "The most GPU instances that can ever run. AWS refuses a desired count above it, so the autoscaler's own maximum must not be larger."
  type        = number
  default     = 1

  validation {
    condition     = var.gpu_max_size >= 1 && var.gpu_max_size <= 4 && floor(var.gpu_max_size) == var.gpu_max_size
    error_message = "gpu_max_size must be a whole number from 1 to 4."
  }
}

variable "gpu_desired" {
  description = "Number of GPU instances to start when the Auto Scaling group is first created. Any value above 0 starts paid GPU instances on apply. Later changes go through the autoscaler: Terraform ignores this value once the group exists."
  type        = number
  default     = 0

  validation {
    condition     = var.gpu_desired >= 0 && var.gpu_desired <= var.gpu_max_size && floor(var.gpu_desired) == var.gpu_desired
    error_message = "gpu_desired must be a whole number from 0 to gpu_max_size."
  }
}

locals {
  # The provider's default_tags reach the launch template itself but not the instances and
  # volumes an Auto Scaling group starts from it, so those values are repeated here.
  gpu_instance_tags = {
    Name       = "${local.name}-gpu"
    project    = "ai-systems-lab"
    workstream = "01"
    ttl        = var.ttl
  }

  # "aws" in arn:aws:ecr:...; the weights bucket is in the same partition as the repository.
  gpu_partition = split(":", var.vllm_ecr_repository_arn)[1]
}

# ---------------------------------------------------------------------------
# Instance role: pull the one vLLM image, read the one model revision's weights
# and be reachable through Session Manager. One inline policy holds every grant;
# there is no managed policy and no attachment.
# ---------------------------------------------------------------------------

resource "aws_iam_role" "gpu" {
  name = "${local.name}-gpu"

  # No aws:SourceAccount condition, unlike the ECS roles: AWS doesn't document it for EC2
  # instance roles, and a condition that never matches would leave the instance without
  # credentials.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "ec2.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      },
    ]
  })

  tags = {
    Name = "${local.name}-gpu"
  }
}

resource "aws_iam_role_policy" "gpu" {
  name = "pull-image-read-weights-and-session-manager"
  role = aws_iam_role.gpu.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # GetAuthorizationToken has no resource-level permissions; AWS accepts only "*".
        Sid      = "EcrAuthToken"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = ["*"]
      },
      {
        Sid    = "EcrPullVllmImage"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = [var.vllm_ecr_repository_arn]
      },
      {
        # First boot copies the files its manifest names one by one, so it needs no s3:ListBucket.
        Sid      = "ReadModelWeights"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = ["arn:${local.gpu_partition}:s3:::${var.weights_bucket_name}/${var.weights_prefix}/${var.model_revision}/*"]
      },
      {
        # This statement and the next are the minimum AWS documents for Session Manager. The
        # managed policy AmazonSSMManagedInstanceCore would also let the instance read every
        # parameter in the account's Parameter Store. The channel actions have no
        # resource-level permissions; AWS accepts only "*".
        Sid    = "SessionManagerChannels"
        Effect = "Allow"
        Action = [
          "ssmmessages:CreateControlChannel",
          "ssmmessages:CreateDataChannel",
          "ssmmessages:OpenControlChannel",
          "ssmmessages:OpenDataChannel",
        ]
        Resource = ["*"]
      },
      {
        # The agent registers its own instance and reports its status.
        Sid      = "SessionManagerStatus"
        Effect   = "Allow"
        Action   = ["ssm:UpdateInstanceInformation"]
        Resource = ["arn:${local.gpu_partition}:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:instance/*"]
      },
    ]
  })
}

resource "aws_iam_instance_profile" "gpu" {
  name = "${local.name}-gpu"
  role = aws_iam_role.gpu.name

  tags = {
    Name = "${local.name}-gpu"
  }
}

# ---------------------------------------------------------------------------
# Launch template. No key pair: access to the instance is through SSM only.
# ---------------------------------------------------------------------------

resource "aws_launch_template" "gpu" {
  name                   = "${local.name}-gpu"
  description            = "vLLM GPU host: IMDSv2 only, encrypted root, no public IP"
  image_id               = var.gpu_ami_id
  instance_type          = var.gpu_instance_type
  update_default_version = true

  user_data = base64encode(templatefile("${path.module}/templates/vllm-user-data.sh.tftpl", {
    aws_region                  = var.aws_region
    vllm_ecr_repository_url     = var.vllm_ecr_repository_url
    vllm_image_digest           = var.vllm_image_digest
    weights_bucket_name         = var.weights_bucket_name
    weights_prefix              = var.weights_prefix
    model_revision              = var.model_revision
    served_model_name           = var.served_model_name
    vllm_max_model_len          = var.vllm_max_model_len
    vllm_max_num_seqs           = var.vllm_max_num_seqs
    vllm_max_num_batched_tokens = var.vllm_max_num_batched_tokens
    vllm_gpu_memory_utilization = var.vllm_gpu_memory_utilization
    vllm_extra_args             = join(" ", var.vllm_extra_args)
  }))

  iam_instance_profile {
    name = aws_iam_instance_profile.gpu.name
  }

  # IMDSv2 only. A hop limit of 1 keeps the instance role's credentials on the host: a
  # reply to a container on Docker's bridge network needs a second hop.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  # The device name must be the AMI's root device. Any other name adds a second volume
  # and leaves the root volume with the AMI's own settings.
  block_device_mappings {
    device_name = "/dev/xvda"

    ebs {
      volume_type           = "gp3"
      volume_size           = var.gpu_root_volume_gb
      encrypted             = true
      delete_on_termination = true
    }
  }

  network_interfaces {
    associate_public_ip_address = false
    security_groups             = [aws_security_group.gpu.id]
    delete_on_termination       = true
  }

  tag_specifications {
    resource_type = "instance"
    tags          = local.gpu_instance_tags
  }

  tag_specifications {
    resource_type = "volume"
    tags          = local.gpu_instance_tags
  }

  tags = {
    Name = "${local.name}-gpu"
  }
}

# ---------------------------------------------------------------------------
# Auto Scaling group: zero instances unless someone asks for one.
# ---------------------------------------------------------------------------

resource "aws_autoscaling_group" "gpu" {
  # The autoscaler finds the group by this name, in LAB_ASG_NAME.
  name                = "${local.name}-gpu"
  vpc_zone_identifier = var.private_subnet_ids

  min_size         = 0
  max_size         = var.inference_backend == "vllm" ? var.gpu_max_size : 0
  desired_capacity = var.inference_backend == "vllm" ? var.gpu_desired : 0

  target_group_arns = [aws_lb_target_group.vllm.arn]

  # Loading the weights takes minutes, and load balancer health checks would replace an
  # instance that is still starting. Docker restarts the container if vLLM exits.
  health_check_type = "EC2"

  # An apply doesn't wait for a GPU instance to boot.
  wait_for_capacity_timeout = "0"

  launch_template {
    id      = aws_launch_template.gpu.id
    version = aws_launch_template.gpu.latest_version
  }

  # The provider's default_tags don't reach an Auto Scaling group. The launch template
  # already tags the instances, so these tags stay on the group.
  dynamic "tag" {
    for_each = local.gpu_instance_tags

    content {
      key                 = tag.key
      value               = tag.value
      propagate_at_launch = false
    }
  }

  # The autoscaler owns the count after creation; without this every apply would reset it.
  # The limits are not ignored: switching to bedrock sets the maximum to 0, and AWS then
  # lowers the desired count to 0 too, so no GPU instance is left running.
  lifecycle {
    ignore_changes = [desired_capacity]
  }

  # First boot gives up on any error and is not retried, so an instance that gpu_desired
  # starts needs its permissions and its way out to AWS before it boots.
  depends_on = [aws_iam_role_policy.gpu, aws_vpc_security_group_egress_rule.gpu_https]
}

# ---------------------------------------------------------------------------
# Target group: the Auto Scaling group registers its instances here, and the
# vllm listener in alb.tf forwards to it.
# ---------------------------------------------------------------------------

resource "aws_lb_target_group" "vllm" {
  #checkov:skip=CKV_AWS_378:Decided: plain HTTP from the ALB to the vLLM host, for both forwarding and the /health check. The hop stays inside the VPC, the host's security group admits only the ALB's, and TLS would need a certificate on every GPU instance.
  name                 = "${local.name}-vllm"
  port                 = 8000
  protocol             = "HTTP"
  target_type          = "instance"
  vpc_id               = var.vpc_id
  deregistration_delay = 120

  health_check {
    path     = "/health"
    port     = "traffic-port"
    protocol = "HTTP"
    matcher  = "200"
  }

  tags = {
    Name = "${local.name}-vllm"
  }
}

# ---------------------------------------------------------------------------
# Security group: vLLM's port in from the internal ALB, HTTPS out. Terraform
# removes AWS's default allow-all egress rule, so the two rules below are the
# only ones on the group.
# ---------------------------------------------------------------------------

resource "aws_security_group" "gpu" {
  name        = "${local.name}-gpu"
  description = "vLLM GPU host: vLLM port from the internal ALB, HTTPS to AWS APIs"
  vpc_id      = var.vpc_id

  tags = {
    Name = "${local.name}-gpu"
  }
}

# The ALB forwards requests and runs the health checks from its own group, so that group
# is the port's only client.
resource "aws_vpc_security_group_ingress_rule" "gpu_from_alb" {
  security_group_id            = aws_security_group.gpu.id
  description                  = "vLLM HTTP port from the internal ALB"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
  referenced_security_group_id = aws_security_group.alb.id
}

# Accepted egress path (2026-12-12): with NAT and no interface endpoints, ECR and SSM sit
# at public AWS addresses, so the instance needs HTTPS beyond the VPC to pull its image and
# to be reachable through SSM. It is IPv4, TCP 443 only: no other port leaves the instance.
resource "aws_vpc_security_group_egress_rule" "gpu_https" {
  security_group_id = aws_security_group.gpu.id
  description       = "HTTPS only, to AWS APIs through the NAT gateway or the S3 gateway endpoint"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

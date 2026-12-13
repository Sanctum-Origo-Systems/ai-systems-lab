# ---------------------------------------------------------------------------
# GPU instance for self-hosted vLLM: its inputs, IAM role, launch template and
# security group. First boot runs templates/vllm-user-data.sh.tftpl, which
# copies the weights to the instance-store disk and starts the digest-pinned
# container.
#
# The Auto Scaling group comes in a separate change (#114). Until then nothing
# starts an instance from this template.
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
  #checkov:skip=CKV_AWS_355:Decided: ssm:UpdateInstanceInformation keeps Resource "*", as in AWS's own Session Manager policy. It only reports the instance's status, and test_serving_gpu.py pins the two statements that may use "*".
  #checkov:skip=CKV_AWS_290:Decided: the write action it flags is the same ssm:UpdateInstanceInformation, for the same reason; see CKV_AWS_355 above.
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
        # The minimum AWS documents for Session Manager. The managed policy
        # AmazonSSMManagedInstanceCore would also let the instance read every parameter in
        # the account's Parameter Store. The ssmmessages actions have no resource-level
        # permissions, and AWS's own policy uses "*" for ssm:UpdateInstanceInformation,
        # which only reports the instance's status.
        Sid    = "SessionManager"
        Effect = "Allow"
        Action = [
          "ssm:UpdateInstanceInformation",
          "ssmmessages:CreateControlChannel",
          "ssmmessages:CreateDataChannel",
          "ssmmessages:OpenControlChannel",
          "ssmmessages:OpenDataChannel",
        ]
        Resource = ["*"]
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
# Launch template.No key pair: access to the instance is through SSM only.
# ---------------------------------------------------------------------------

resource "aws_launch_template" "gpu" {
  name                   = "${local.name}-gpu"
  description            = "vLLM GPU host: IMDSv2 only, encrypted root, no public IP"
  image_id               = var.gpu_ami_id
  instance_type          = var.gpu_instance_type
  update_default_version = true

  user_data = base64encode(templatefile("${path.module}/templates/vllm-user-data.sh.tftpl", {
    aws_region              = var.aws_region
    vllm_ecr_repository_url = var.vllm_ecr_repository_url
    vllm_image_digest       = var.vllm_image_digest
    weights_bucket_name     = var.weights_bucket_name
    weights_prefix          = var.weights_prefix
    model_revision          = var.model_revision
    served_model_name       = var.served_model_name
    vllm_max_model_len      = var.vllm_max_model_len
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
# Security group: nothing in, HTTPS out. Terraform removes AWS's default
# allow-all egress rule, so the rule below is the only one on the group.
# ---------------------------------------------------------------------------

resource "aws_security_group" "gpu" {
  name        = "${local.name}-gpu"
  description = "vLLM GPU host: no ingress, HTTPS to AWS APIs"
  vpc_id      = var.vpc_id

  tags = {
    Name = "${local.name}-gpu"
  }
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

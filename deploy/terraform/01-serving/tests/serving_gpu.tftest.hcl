# Offline GPU test: the mocked AWS provider needs no credentials and makes no AWS calls.
# Run with: terraform -chdir=deploy/terraform/01-serving init -backend=false && terraform -chdir=deploy/terraform/01-serving test
#
# Each apply run renders gpu.tf against the mock and inspects the launch template, the
# decoded user data and the decoded role policies. Expected values are written out rather
# than read back from the variables, so a wrong reference in gpu.tf cannot match itself.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  # The rest of the root validates these ARNs, so the mocks must return real-shaped ones.
  # No assertion reads them. The mock generates a separate value for every ID and ARN not
  # set here, and the resources the assertions compare get their own in the overrides below.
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
      arn = "arn:aws:iam::111111111111:role/ai-systems-lab-01-ecs-role"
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

  # An Auto Scaling group that uses the template accepts only an ID of this shape (#114).
  mock_resource "aws_launch_template" {
    defaults = {
      id = "lt-0123456789abcdef0"
    }
  }
}

override_resource {
  target = aws_iam_role.gpu
  values = {
    id  = "example-gpu-role-id"
    arn = "arn:aws:iam::111111111111:role/ai-systems-lab-01-gpu"
  }
}

override_resource {
  target = aws_iam_instance_profile.gpu
  values = {
    id  = "example-gpu-instance-profile-id"
    arn = "arn:aws:iam::111111111111:instance-profile/ai-systems-lab-01-gpu"
  }
}

override_resource {
  target = aws_security_group.gpu
  values = {
    id  = "sg-0123456789abcdef0"
    arn = "arn:aws:ec2:us-east-1:111111111111:security-group/sg-0123456789abcdef0"
  }
}

variables {
  ttl                  = "2026-12-31"
  vpc_id               = "vpc-0123456789abcdef0"
  private_subnet_ids   = ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
  ecr_repository_arn   = "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab-01"
  ecr_repository_url   = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01"
  serving_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  gpu_asg_arn          = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup:0a1b2c3d-0000-4000-8000-000000000000:autoScalingGroupName/ai-systems-lab-01-gpu"
  bedrock_model_arn    = "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0"

  # gpu_instance_type, gpu_root_volume_gb and vllm_max_model_len are left out on purpose:
  # the vllm runs check their defaults. The vLLM digest differs from the serving one, and
  # the served name from the weights prefix, so neither can stand in for the other.
  gpu_ami_id              = "ami-0123456789abcdef0"
  vllm_ecr_repository_url = "111111111111.dkr.ecr.us-east-1.amazonaws.com/lab/vllm"
  vllm_ecr_repository_arn = "arn:aws:ecr:us-east-1:111111111111:repository/lab/vllm"
  vllm_image_digest       = "sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
  weights_bucket_name     = "example-lab-weights"
  weights_prefix          = "models/lab-fictional-chat-7b"
  model_revision          = "0123456789abcdef0123456789abcdef01234567"
  served_model_name       = "lab-fictional-chat"

  # Required by observability.tf.
  adot_image_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

  # Outputs of 01-data.
  jobs_queue_arn           = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
  results_bucket_arn       = "arn:aws:s3:::ai-systems-lab-01-results-example"
  prometheus_workspace_arn = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef-0123-456789abcdef"
  prometheus_endpoint      = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-01234567-89ab-cdef-0123-456789abcdef/"
}

run "vllm_launch_template" {
  command = apply

  variables {
    inference_backend = "vllm"
  }

  assert {
    condition = (
      aws_launch_template.gpu.image_id == "ami-0123456789abcdef0" &&
      aws_launch_template.gpu.instance_type == "g6.xlarge"
    )
    error_message = "The launch template must use gpu_ami_id and, by default, a g6.xlarge."
  }

  assert {
    condition = (
      one(aws_launch_template.gpu.iam_instance_profile).name == aws_iam_instance_profile.gpu.name &&
      aws_iam_instance_profile.gpu.role == aws_iam_role.gpu.name
    )
    error_message = "The launch template must name the GPU instance profile, and that profile must hold the GPU role."
  }

  assert {
    condition = (
      one(aws_launch_template.gpu.metadata_options).http_endpoint == "enabled" &&
      one(aws_launch_template.gpu.metadata_options).http_tokens == "required" &&
      one(aws_launch_template.gpu.metadata_options).http_put_response_hop_limit == 1
    )
    error_message = "The launch template must require IMDSv2 with a hop limit of 1."
  }

  # The provider holds these booleans as strings, hence tostring().
  assert {
    condition = (
      one(aws_launch_template.gpu.block_device_mappings).device_name == "/dev/xvda" &&
      tostring(one(one(aws_launch_template.gpu.block_device_mappings).ebs).encrypted) == "true" &&
      one(one(aws_launch_template.gpu.block_device_mappings).ebs).volume_size == 100
    )
    error_message = "The only block device must be the root volume, encrypted and 100 GiB by default."
  }

  assert {
    condition     = tostring(one(aws_launch_template.gpu.network_interfaces).associate_public_ip_address) == "false"
    error_message = "The instance must get no public IP."
  }

  assert {
    condition = (
      toset(one(aws_launch_template.gpu.network_interfaces).security_groups) == toset([aws_security_group.gpu.id]) &&
      try(length(aws_launch_template.gpu.vpc_security_group_ids), 0) == 0 &&
      try(length(aws_launch_template.gpu.security_group_names), 0) == 0
    )
    error_message = "The launch template's only security group must be the GPU one."
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.gpu_https.security_group_id == aws_security_group.gpu.id &&
      aws_vpc_security_group_egress_rule.gpu_https.ip_protocol == "tcp" &&
      aws_vpc_security_group_egress_rule.gpu_https.from_port == 443 &&
      aws_vpc_security_group_egress_rule.gpu_https.to_port == 443 &&
      aws_vpc_security_group_egress_rule.gpu_https.cidr_ipv4 == "0.0.0.0/0"
    )
    error_message = "The gpu_https rule must be TCP 443 to 0.0.0.0/0 on the GPU security group."
  }

  assert {
    condition = {
      for specification in aws_launch_template.gpu.tag_specifications :
      specification.resource_type => specification.tags
      } == {
      instance = tomap({
        Name       = "ai-systems-lab-01-gpu"
        project    = "ai-systems-lab"
        workstream = "01"
        ttl        = "2026-12-31"
      })
      volume = tomap({
        Name       = "ai-systems-lab-01-gpu"
        project    = "ai-systems-lab"
        workstream = "01"
        ttl        = "2026-12-31"
      })
    }
    error_message = "Instances and volumes must each carry the Name, project, workstream and ttl tags."
  }
}

run "vllm_user_data" {
  command = apply

  variables {
    inference_backend = "vllm"
  }

  assert {
    condition     = strcontains(base64decode(aws_launch_template.gpu.user_data), "image='111111111111.dkr.ecr.us-east-1.amazonaws.com/lab/vllm@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210'")
    error_message = "The user data must name the image as <repository url>@<digest>."
  }

  assert {
    condition     = strcontains(base64decode(aws_launch_template.gpu.user_data), "weights_uri='s3://example-lab-weights/models/lab-fictional-chat-7b/0123456789abcdef0123456789abcdef01234567'")
    error_message = "The user data must hold the weights URI, ending in the model revision."
  }

  assert {
    condition = (
      strcontains(base64decode(aws_launch_template.gpu.user_data), "region='us-east-1'") &&
      strcontains(base64decode(aws_launch_template.gpu.user_data), "--served-model-name 'lab-fictional-chat'") &&
      strcontains(base64decode(aws_launch_template.gpu.user_data), "--max-model-len '8192'")
    )
    error_message = "The user data must hold the region, the served model name and the default maximum model length."
  }

  # The script's own shell expansions are correct in the output, so only the eight names
  # templatefile() receives are looked for.
  assert {
    condition = length([
      for placeholder in [
        "$${aws_region}",
        "$${vllm_ecr_repository_url}",
        "$${vllm_image_digest}",
        "$${weights_bucket_name}",
        "$${weights_prefix}",
        "$${model_revision}",
        "$${served_model_name}",
        "$${vllm_max_model_len}",
      ] : placeholder if strcontains(base64decode(aws_launch_template.gpu.user_data), placeholder)
    ]) == 0
    error_message = "The user data must leave no template variable unrendered."
  }

  # The joined string is a doubled dollar sign and a brace: the template's escape.
  assert {
    condition     = !strcontains(base64decode(aws_launch_template.gpu.user_data), join("", ["$", "$${"]))
    error_message = "The user data must hold no leftover template escape."
  }
}

run "vllm_role" {
  command = apply

  variables {
    inference_backend = "vllm"
  }

  assert {
    condition     = aws_iam_role_policy.gpu.role == aws_iam_role.gpu.id
    error_message = "The GPU policy must be on the GPU role."
  }

  # The exact key set also rules out NotAction, NotResource and an unexpected Condition.
  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.gpu.policy).Statement) == 5 &&
      alltrue([
        for statement in jsondecode(aws_iam_role_policy.gpu.policy).Statement :
        statement.Effect == "Allow" &&
        toset(keys(statement)) == toset(["Action", "Effect", "Resource", "Sid"])
      ])
    )
    error_message = "The GPU policy must have exactly five plain Allow statements."
  }

  assert {
    condition = {
      for statement in jsondecode(aws_iam_role_policy.gpu.policy).Statement :
      statement.Sid => toset(flatten([statement.Action]))
      } == {
      EcrAuthToken = toset(["ecr:GetAuthorizationToken"])
      EcrPullVllmImage = toset([
        "ecr:BatchCheckLayerAvailability",
        "ecr:BatchGetImage",
        "ecr:GetDownloadUrlForLayer",
      ])
      ReadModelWeights = toset(["s3:GetObject"])
      SessionManagerChannels = toset([
        "ssmmessages:CreateControlChannel",
        "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel",
        "ssmmessages:OpenDataChannel",
      ])
      SessionManagerStatus = toset(["ssm:UpdateInstanceInformation"])
    }
    error_message = "Each statement of the GPU policy must hold exactly its expected actions."
  }

  assert {
    condition = {
      for statement in jsondecode(aws_iam_role_policy.gpu.policy).Statement :
      statement.Sid => toset(flatten([statement.Resource]))
      } == {
      EcrAuthToken           = toset(["*"])
      EcrPullVllmImage       = toset(["arn:aws:ecr:us-east-1:111111111111:repository/lab/vllm"])
      ReadModelWeights       = toset(["arn:aws:s3:::example-lab-weights/models/lab-fictional-chat-7b/0123456789abcdef0123456789abcdef01234567/*"])
      SessionManagerChannels = toset(["*"])
      SessionManagerStatus   = toset(["arn:aws:ec2:us-east-1:111111111111:instance/*"])
    }
    error_message = "Each statement of the GPU policy must name exactly its expected resource; only EcrAuthToken and SessionManagerChannels may name *."
  }

  assert {
    condition = jsondecode(aws_iam_role.gpu.assume_role_policy).Statement == [
      {
        Effect    = "Allow"
        Principal = { Service = "ec2.amazonaws.com" }
        Action    = "sts:AssumeRole"
      },
    ]
    error_message = "The GPU role must trust only ec2.amazonaws.com."
  }
}

# The other backend, with every default overridden and another region and partition, so a
# value written into gpu.tf instead of read from its variable fails here.
run "bedrock_with_overrides" {
  command = apply

  variables {
    inference_backend       = "bedrock"
    aws_region              = "us-gov-west-1"
    vllm_ecr_repository_url = "111111111111.dkr.ecr.us-gov-west-1.amazonaws.com/lab/vllm"
    vllm_ecr_repository_arn = "arn:aws-us-gov:ecr:us-gov-west-1:111111111111:repository/lab/vllm"
    gpu_instance_type       = "g5.2xlarge"
    gpu_root_volume_gb      = 150
    vllm_max_model_len      = 4096
  }

  assert {
    condition = (
      aws_launch_template.gpu.instance_type == "g5.2xlarge" &&
      one(one(aws_launch_template.gpu.block_device_mappings).ebs).volume_size == 150
    )
    error_message = "gpu_instance_type and gpu_root_volume_gb must reach the launch template."
  }

  assert {
    condition = (
      strcontains(base64decode(aws_launch_template.gpu.user_data), "region='us-gov-west-1'") &&
      strcontains(base64decode(aws_launch_template.gpu.user_data), "image='111111111111.dkr.ecr.us-gov-west-1.amazonaws.com/lab/vllm@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210'") &&
      strcontains(base64decode(aws_launch_template.gpu.user_data), "--max-model-len '4096'")
    )
    error_message = "aws_region, vllm_ecr_repository_url and vllm_max_model_len must reach the user data."
  }

  assert {
    condition = {
      for statement in jsondecode(aws_iam_role_policy.gpu.policy).Statement :
      statement.Sid => toset(flatten([statement.Resource]))
      } == {
      EcrAuthToken           = toset(["*"])
      EcrPullVllmImage       = toset(["arn:aws-us-gov:ecr:us-gov-west-1:111111111111:repository/lab/vllm"])
      ReadModelWeights       = toset(["arn:aws-us-gov:s3:::example-lab-weights/models/lab-fictional-chat-7b/0123456789abcdef0123456789abcdef01234567/*"])
      SessionManagerChannels = toset(["*"])
      SessionManagerStatus   = toset(["arn:aws-us-gov:ec2:us-gov-west-1:111111111111:instance/*"])
    }
    error_message = "The GPU policy's resources must follow the repository ARN's partition and aws_region."
  }
}

run "rejects_wildcard_vllm_repository_arn" {
  command = plan

  variables {
    inference_backend       = "vllm"
    vllm_ecr_repository_arn = "arn:aws:ecr:us-east-1:111111111111:repository/lab/*"
  }

  expect_failures = [var.vllm_ecr_repository_arn]
}

run "rejects_vllm_image_tag" {
  command = plan

  variables {
    inference_backend = "vllm"
    vllm_image_digest = "v1.2.3"
  }

  expect_failures = [var.vllm_image_digest]
}

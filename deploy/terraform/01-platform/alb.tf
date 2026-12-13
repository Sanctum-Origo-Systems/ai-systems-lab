# ---------------------------------------------------------------------------
# Internal ALB in front of the admission service (port 80) and the vLLM GPU host
# (port 8000).
#
# The ALB has no public address. Its only clients are this stack's ECS tasks:
#   - Port 80: an ECS Exec port-forwarding session starts on the admission task
#     and opens a tunnel to the ALB's listener, so a load test reaches the ALB
#     through the task.
#   - Port 8000: the services call vLLM.
# ---------------------------------------------------------------------------

resource "aws_lb" "admission" {
  #checkov:skip=CKV_AWS_91:Decided: no ALB access logs. The only clients are this stack's own ECS tasks, admission logs every request itself, and a log bucket would be a second bucket to secure and tear down for a lab stack that lives a few days.
  #checkov:skip=CKV_AWS_150:Decided: no deletion protection. The stack carries a ttl tag and is destroyed after every demo; protection would make every teardown a two-step apply.
  #checkov:skip=CKV2_AWS_20:Decided: no HTTP-to-HTTPS redirect. The internal ALB serves plain HTTP only, inside the VPC, and has no certificate to redirect to.
  #checkov:skip=CKV2_AWS_28:Decided: no WAF. The ALB is internal and admits only the admission task's security group, so no untrusted traffic reaches it.
  name               = "${local.name}-admission"
  internal           = true
  load_balancer_type = "application"
  subnets            = var.private_subnet_ids
  security_groups    = [aws_security_group.alb.id]

  drop_invalid_header_fields = true

  tags = {
    Name = "${local.name}-admission"
  }
}

resource "aws_lb_target_group" "admission" {
  #checkov:skip=CKV_AWS_378:Decided: plain HTTP from the ALB to admission tasks, for both forwarding and the /healthz health check. The hop stays inside the VPC between two security groups that admit only each other, and TLS would need a certificate inside every admission container.
  name        = "${local.name}-admission"
  port        = 8080
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = var.vpc_id

  health_check {
    path     = "/healthz"
    port     = "traffic-port"
    protocol = "HTTP"
    matcher  = "200"
  }

  tags = {
    Name = "${local.name}-admission"
  }
}

resource "aws_lb_listener" "http" {
  #checkov:skip=CKV_AWS_2:Decided: HTTP listener, no HTTPS. The ALB is internal, reached only through the ECS Exec tunnel, which is already encrypted, and an ACM certificate needs a domain this lab does not own.
  #checkov:skip=CKV_AWS_103:Decided: no TLS policy because the listener is HTTP only; see CKV_AWS_2 above.
  load_balancer_arn = aws_lb.admission.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.admission.arn
  }
}

# vLLM gets a listener of its own, not a rule on port 80: its /v1 and /metrics paths
# overlap with admission's. Its target group is in gpu.tf.
resource "aws_lb_listener" "vllm" {
  #checkov:skip=CKV_AWS_2:Decided: HTTP listener, no HTTPS. The ALB is internal, this port admits only the ECS tasks' security group, and an ACM certificate needs a domain this lab does not own.
  #checkov:skip=CKV_AWS_103:Decided: no TLS policy because the listener is HTTP only; see CKV_AWS_2 above.
  load_balancer_arn = aws_lb.admission.arn
  port              = 8000
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.vllm.arn
  }
}

# ---------------------------------------------------------------------------
# Security groups. Every rule is a separate rule resource, and the groups hold
# no inline blocks. Terraform removes AWS's default allow-all egress rule, so
# these rules are the only ones on either group.
# ---------------------------------------------------------------------------

resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "Internal ALB for admission: listener from admission tasks, forwards to admission tasks"
  vpc_id      = var.vpc_id

  tags = {
    Name = "${local.name}-alb"
  }
}

resource "aws_security_group" "admission" {
  #checkov:skip=CKV2_AWS_5:False positive: the three ECS services in 01-serving attach this group through the service_security_group_id output. checkov reads each root alone, so it can't see them.
  name        = "${local.name}-admission"
  description = "Admission tasks: traffic from the internal ALB, HTTPS to AWS APIs"
  vpc_id      = var.vpc_id

  tags = {
    Name = "${local.name}-admission"
  }
}

resource "aws_vpc_security_group_ingress_rule" "alb_from_admission" {
  #checkov:skip=CKV_AWS_260:False positive: this rule has no CIDR at all. Its only source is the admission task security group, so nothing outside that group can reach port 80.
  security_group_id            = aws_security_group.alb.id
  description                  = "Listener port from the ECS Exec tunnel on admission tasks"
  ip_protocol                  = "tcp"
  from_port                    = 80
  to_port                      = 80
  referenced_security_group_id = aws_security_group.admission.id
}

resource "aws_vpc_security_group_egress_rule" "alb_to_admission" {
  security_group_id            = aws_security_group.alb.id
  description                  = "Forwarding and health checks to admission tasks"
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
  referenced_security_group_id = aws_security_group.admission.id
}

# All three ECS services use the admission group, so they are port 8000's only clients.
resource "aws_vpc_security_group_ingress_rule" "alb_vllm_from_admission" {
  security_group_id            = aws_security_group.alb.id
  description                  = "vLLM listener port from the ECS services"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
  referenced_security_group_id = aws_security_group.admission.id
}

resource "aws_vpc_security_group_egress_rule" "alb_to_gpu" {
  security_group_id            = aws_security_group.alb.id
  description                  = "Forwarding and health checks to the vLLM GPU host"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
  referenced_security_group_id = aws_security_group.gpu.id
}

resource "aws_vpc_security_group_ingress_rule" "admission_from_alb" {
  security_group_id            = aws_security_group.admission.id
  description                  = "Admission HTTP port from the internal ALB"
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
  referenced_security_group_id = aws_security_group.alb.id
}

# Decided egress path (architecture, 2026-11-28): one NAT gateway plus the S3 gateway
# endpoint, with interface endpoints optional and off. Over NAT, ECR, CloudWatch Logs,
# ssmmessages (ECS Exec), SQS and STS sit at public AWS addresses, so the tasks need
# HTTPS beyond the VPC. This rule also covers the S3 gateway endpoint and, when they are
# on, the interface endpoints. It is IPv4, TCP 443 only: no other port leaves the VPC.
resource "aws_vpc_security_group_egress_rule" "admission_https" {
  security_group_id = aws_security_group.admission.id
  description       = "HTTPS only, to AWS APIs through the NAT gateway, the S3 gateway endpoint or interface endpoints"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "admission_to_alb_vllm" {
  security_group_id            = aws_security_group.admission.id
  description                  = "vLLM listener port on the ALB, for the ECS services"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
  referenced_security_group_id = aws_security_group.alb.id
}

resource "aws_vpc_security_group_egress_rule" "admission_to_alb" {
  security_group_id            = aws_security_group.admission.id
  description                  = "Listener port on the ALB, for the ECS Exec tunnel that starts on admission tasks"
  ip_protocol                  = "tcp"
  from_port                    = 80
  to_port                      = 80
  referenced_security_group_id = aws_security_group.alb.id
}

# ---------------------------------------------------------------------------
# Internal ALB in front of the admission service.
#
# The ALB has no public address. Its only client is the admission task itself:
# an ECS Exec port-forwarding session starts on the admission task and opens a
# tunnel to the ALB's listener, so a load test reaches the ALB through the task.
# ---------------------------------------------------------------------------

resource "aws_lb" "admission" {
  #checkov:skip=CKV_AWS_91:Decided: no ALB access logs. The only client is the ECS Exec tunnel from the admission task, admission logs every request itself, and a log bucket would be a second bucket to secure and tear down for a lab stack that lives a few days.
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

# ---------------------------------------------------------------------------
# Security groups. Every rule is a separate rule resource, and the groups hold
# no inline blocks. Terraform removes AWS's default allow-all egress rule, so
# these rules are the only ones on either group.
# ---------------------------------------------------------------------------

data "aws_region" "current" {}

# The base VPC reaches S3 through a Gateway endpoint. That traffic is addressed to the
# regional S3 prefix list, not to the VPC CIDR, so it needs its own egress rule.
data "aws_ec2_managed_prefix_list" "s3" {
  name = "com.amazonaws.${data.aws_region.current.region}.s3"
}

resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "Internal ALB for admission: listener from admission tasks, forwards to admission tasks"
  vpc_id      = var.vpc_id

  tags = {
    Name = "${local.name}-alb"
  }
}

resource "aws_security_group" "admission" {
  #checkov:skip=CKV2_AWS_5:Decided: the admission ECS service that attaches this group is added in a later change; the ALB rules reference it now so both groups are defined together.
  name        = "${local.name}-admission"
  description = "Admission tasks: traffic from the internal ALB, HTTPS to AWS endpoints"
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

resource "aws_vpc_security_group_ingress_rule" "admission_from_alb" {
  security_group_id            = aws_security_group.admission.id
  description                  = "Admission HTTP port from the internal ALB"
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
  referenced_security_group_id = aws_security_group.alb.id
}

resource "aws_vpc_security_group_egress_rule" "admission_to_vpc_endpoints" {
  security_group_id = aws_security_group.admission.id
  description       = "HTTPS to interface VPC endpoints inside the VPC"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = var.vpc_cidr
}

resource "aws_vpc_security_group_egress_rule" "admission_to_s3" {
  security_group_id = aws_security_group.admission.id
  description       = "HTTPS to S3 through the Gateway endpoint (ECR image layers, results bucket)"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  prefix_list_id    = data.aws_ec2_managed_prefix_list.s3.id
}

resource "aws_vpc_security_group_egress_rule" "admission_to_alb" {
  security_group_id            = aws_security_group.admission.id
  description                  = "Listener port on the ALB, for the ECS Exec tunnel that starts on admission tasks"
  ip_protocol                  = "tcp"
  from_port                    = 80
  to_port                      = 80
  referenced_security_group_id = aws_security_group.alb.id
}

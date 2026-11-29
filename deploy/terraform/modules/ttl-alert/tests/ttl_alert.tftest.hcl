# Offline tests: the mocked AWS provider needs no credentials and makes no AWS calls.
# The archive provider is real: it zips deploy/lambda/ttl_alert/handler.py locally.
# Run with: terraform -chdir=deploy/terraform/modules/ttl-alert init -backend=false && terraform -chdir=deploy/terraform/modules/ttl-alert test
# The alert address below is a placeholder; the real one lives only in an uncommitted terraform.tfvars.

mock_provider "aws" {
  # Only the provider-computed role ARN is mocked, because aws_lambda_function validates
  # its role argument as an ARN. The role's name, trust policy and inline policy stay
  # as the module computes them, so every assertion on them reads real values.
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/ttl-alert-test"
    }
  }
}

# Computed ARNs must look like ARNs, or the provider's own validation rejects the generated values.
override_resource {
  target = aws_sns_topic.this
  values = {
    arn = "arn:aws:sns:us-east-1:111111111111:ai-systems-lab-ttl-alert"
  }
}

override_resource {
  target = aws_cloudwatch_log_group.this
  values = {
    arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/lambda/ai-systems-lab-ttl-alert"
  }
}

override_resource {
  target = aws_lambda_function.this
  values = {
    arn = "arn:aws:lambda:us-east-1:111111111111:function:ai-systems-lab-ttl-alert"
  }
}

override_resource {
  target = aws_cloudwatch_event_rule.schedule
  values = {
    arn = "arn:aws:events:us-east-1:111111111111:rule/ai-systems-lab-ttl-alert"
  }
}

variables {
  alert_email = "ttl-alerts@example.invalid"
}

run "defaults" {
  command = apply

  assert {
    condition     = aws_lambda_function.this.handler == "handler.handler" && startswith(aws_lambda_function.this.runtime, "python3.")
    error_message = "Lambda must run handler.handler on a Python runtime."
  }

  assert {
    condition     = aws_lambda_function.this.filename == data.archive_file.handler.output_path && aws_lambda_function.this.source_code_hash == data.archive_file.handler.output_base64sha256
    error_message = "Lambda must deploy the archive_file package of handler.py."
  }

  assert {
    condition     = endswith(data.archive_file.handler.source_file, "lambda/ttl_alert/handler.py")
    error_message = "Package must contain deploy/lambda/ttl_alert/handler.py."
  }

  assert {
    condition = aws_lambda_function.this.environment[0].variables == tomap({
      LAB_TTL_ALERT_TOPIC_ARN   = aws_sns_topic.this.arn
      LAB_TTL_ALERT_PROJECT_TAG = "ai-systems-lab"
    })
    error_message = "Lambda environment must carry the topic ARN and the project tag value only."
  }

  assert {
    condition     = aws_cloudwatch_event_rule.schedule.schedule_expression == "rate(1 day)"
    error_message = "Schedule must default to daily."
  }

  assert {
    condition     = aws_cloudwatch_event_target.lambda.rule == aws_cloudwatch_event_rule.schedule.name && aws_cloudwatch_event_target.lambda.arn == aws_lambda_function.this.arn
    error_message = "Schedule rule must target the Lambda function."
  }

  assert {
    condition     = aws_lambda_permission.events.principal == "events.amazonaws.com" && aws_lambda_permission.events.source_arn == aws_cloudwatch_event_rule.schedule.arn && aws_lambda_permission.events.action == "lambda:InvokeFunction"
    error_message = "Only this schedule rule may invoke the function."
  }

  assert {
    condition     = aws_sns_topic_subscription.email.protocol == "email" && aws_sns_topic_subscription.email.endpoint == var.alert_email && aws_sns_topic_subscription.email.topic_arn == aws_sns_topic.this.arn
    error_message = "Topic must have an email subscription to var.alert_email."
  }

  assert {
    condition     = aws_cloudwatch_log_group.this.name == "/aws/lambda/ai-systems-lab-ttl-alert" && aws_cloudwatch_log_group.this.retention_in_days == 7
    error_message = "Log group must be /aws/lambda/<function_name> with 7-day retention."
  }

  assert {
    condition     = length(jsondecode(aws_iam_role.this.assume_role_policy).Statement) == 1
    error_message = "Trust policy must have exactly one statement."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.this.assume_role_policy).Statement[0].Principal == { Service = "lambda.amazonaws.com" } &&
      jsondecode(aws_iam_role.this.assume_role_policy).Statement[0].Action == "sts:AssumeRole" &&
      jsondecode(aws_iam_role.this.assume_role_policy).Statement[0].Effect == "Allow"
    )
    error_message = "Only lambda.amazonaws.com may assume the role."
  }

  assert {
    condition     = length(jsondecode(aws_iam_role_policy.this.policy).Statement) == 3
    error_message = "Role policy must have exactly three statements."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.this.policy).Statement[0].Action == ["tag:GetResources"] &&
      jsondecode(aws_iam_role_policy.this.policy).Statement[0].Resource == "*"
    )
    error_message = "Statement 1 must allow tag:GetResources on * only."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.this.policy).Statement[1].Action == ["sns:Publish"] &&
      jsondecode(aws_iam_role_policy.this.policy).Statement[1].Resource == aws_sns_topic.this.arn
    )
    error_message = "Statement 2 must allow sns:Publish on this module's topic only."
  }

  assert {
    condition = (
      toset(jsondecode(aws_iam_role_policy.this.policy).Statement[2].Action) == toset(["logs:CreateLogStream", "logs:PutLogEvents"]) &&
      jsondecode(aws_iam_role_policy.this.policy).Statement[2].Resource == [aws_cloudwatch_log_group.this.arn, "${aws_cloudwatch_log_group.this.arn}:*"]
    )
    error_message = "Statement 3 must allow CreateLogStream and PutLogEvents on this module's log group only."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.this.policy).Statement :
      s.Effect == "Allow" && alltrue([for a in s.Action : a == "logs:PutLogEvents" || length(regexall("(?i)(delete|terminate|stop|modify|put.*policy|\\*)", a)) == 0])
    ])
    error_message = "No wildcard or destructive action may appear in the role policy."
  }

  assert {
    condition     = aws_iam_role_policy_attachments_exclusive.this.role_name == aws_iam_role.this.name && length(aws_iam_role_policy_attachments_exclusive.this.policy_arns) == 0
    error_message = "Role must exclusively have no managed policies."
  }

  assert {
    condition = (
      output.topic_arn == aws_sns_topic.this.arn &&
      output.function_name == "ai-systems-lab-ttl-alert" &&
      output.role_arn == aws_iam_role.this.arn &&
      output.log_group_name == "/aws/lambda/ai-systems-lab-ttl-alert"
    )
    error_message = "Outputs must match the resources."
  }
}

run "custom_schedule_and_name" {
  command = apply

  variables {
    function_name       = "lab-ttl-check"
    schedule_expression = "cron(0 13 * * ? *)"
  }

  assert {
    condition     = aws_cloudwatch_event_rule.schedule.schedule_expression == "cron(0 13 * * ? *)"
    error_message = "Schedule must come from var.schedule_expression."
  }

  assert {
    condition     = aws_lambda_function.this.function_name == "lab-ttl-check" && aws_cloudwatch_log_group.this.name == "/aws/lambda/lab-ttl-check"
    error_message = "Log group name must follow var.function_name."
  }
}

run "rejects_bad_alert_email" {
  command = plan

  variables {
    alert_email = "not-an-address"
  }

  expect_failures = [var.alert_email]
}

# ttl-alert module

Runs a daily check that emails a list of lab resources whose `ttl` tag has expired,
is missing or is malformed. It reports; it never deletes.

## What it creates

| Resource | Purpose |
| --- | --- |
| `aws_lambda_function` | Runs `deploy/lambda/ttl_alert/handler.py` (`handler.handler`, Python 3.13). The single file is zipped by the `archive_file` data source at plan time. Reserved concurrency 1. |
| `aws_cloudwatch_event_rule` + target + `aws_lambda_permission` | Invokes the function on `schedule_expression` (daily by default). Only this rule may invoke it. |
| `aws_sns_topic` + email subscription | Receives one message per run that finds something. The subscription goes to `alert_email`, which must confirm it once. |
| `aws_cloudwatch_log_group` | `/aws/lambda/<function_name>`, 7-day retention. Created before the function so Lambda never makes its own group with no retention. |
| `aws_iam_role` + `aws_iam_role_policy` | Execution role, see below. |
| `aws_iam_role_policy_attachments_exclusive` | `policy_arns = []`: any managed policy attached to the role outside Terraform is detached on the next apply. |

The function's environment carries `LAB_TTL_ALERT_TOPIC_ARN` (this module's topic) and
`LAB_TTL_ALERT_PROJECT_TAG` (`project_tag`), so the handler holds no ARN or endpoint.

## Inputs

| Name | Default | Description |
| --- | --- | --- |
| `alert_email` | (required) | Address subscribed to the topic. Set only in an uncommitted `terraform.tfvars`. |
| `function_name` | `ai-systems-lab-ttl-alert` | Names the function, role, policy, topic, rule and log group. |
| `schedule_expression` | `rate(1 day)` | EventBridge `rate(...)` or `cron(...)` expression. |
| `project_tag` | `ai-systems-lab` | Value of the `project` tag the check scans for. |

## Outputs

`topic_arn`, `function_name`, `role_arn`, `log_group_name`. `alert_email` is deliberately not an output.

## What the role may do

The trust policy admits `lambda.amazonaws.com` only. The one inline policy has three statements:

1. `tag:GetResources` on `*`. The tagging API has no resource-level permissions, and the call is read-only.
2. `sns:Publish` on this module's topic ARN only.
3. `logs:CreateLogStream` and `logs:PutLogEvents` on this module's log group (and its streams) only.

No wildcard actions, no Delete, Terminate, Stop or Modify actions, and no managed policies.

## Why alert-only

Everything the check finds was created by Terraform. If the function deleted or stopped
those resources itself, state would drift from reality: the next `make tf-plan` would
want to recreate them, and `make tf-destroy` would fail on resources that no longer
exist. Reporting keeps Terraform the only writer; the operator acts on the email with
`make tf-destroy` or by fixing the tag.

## Trade-offs

- The topic and log group use AWS-managed encryption. A customer-managed key would add
  KMS permissions to the role and a monthly key cost for data that is only ARNs and tag values.
- No VPC, X-Ray, dead-letter queue or code signing: each is skipped inline in `main.tf`
  with its reason. A missed run is visible in the log group and the next day's run repeats the report.

## Tests

- `tests/ttl_alert.tftest.hcl`: `terraform test` against a mocked AWS provider; no
  credentials or network once providers are initialised.
- `tests/test_ttl_alert_module.py`: offline pytest checks on the `.tf` source (no managed
  policy attachments, empty exclusive attachment list, 7-day retention, exact action set).

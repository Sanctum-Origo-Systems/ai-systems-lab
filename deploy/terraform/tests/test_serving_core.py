"""Offline guards on the 01-data, 01-platform and 01-serving roots' .tf source: no terraform
binary needed.

test_serving_layers.py checks what the roots share and what passes between them.
"""

import re
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
ROOT = TERRAFORM / "01-serving"
DATA = TERRAFORM / "01-data"
PLATFORM = TERRAFORM / "01-platform"
BASE = TERRAFORM / "base"
EACH_ROOT = pytest.mark.parametrize("root", [DATA, PLATFORM, ROOT], ids=lambda root: root.name)
EXPECTED_FILES = (
    "versions.tf",
    "providers.tf",
    "variables.tf",
    "main.tf",
    "outputs.tf",
    "backend.hcl.example",
    "terraform.tfvars.example",
)


def _strip_comments(text: str) -> str:
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _tf_files(root: Path) -> list[Path]:
    """Every .tf file under root, at any depth, except the provider cache from `init`."""
    return sorted(p for p in root.rglob("*.tf") if ".terraform" not in p.relative_to(root).parts)


def _source(root: Path = ROOT) -> str:
    files = _tf_files(root)
    assert files, f"no .tf files under {root}"
    return "\n".join(_strip_comments(p.read_text()) for p in files)


def _block_body(source: str, header: str) -> str:
    """Return the body of the single block whose header matches the regex `header`."""
    matches = list(re.finditer(header + r"\s*\{", source))
    assert len(matches) == 1, f"expected exactly one block matching {header!r}, got {len(matches)}"
    depth, start = 1, matches[0].end()
    i = start
    while depth:
        assert i < len(source), f"unbalanced braces in block {header!r}"
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
        i += 1
    return source[start : i - 1]


def _resource(resource_type: str, name: str, root: Path = DATA) -> str:
    return _block_body(_source(root), rf'resource\s+"{resource_type}"\s+"{name}"')


def _variable(name: str, root: Path = ROOT) -> str:
    return _block_body(_source(root), rf'variable\s+"{name}"')


def _attr(body: str, key: str) -> str:
    """The right-hand side of `key = value` on one line of body (quoted keys allowed)."""
    match = re.search(rf'^\s*"?{re.escape(key)}"?\s*=\s*(.+?)\s*$', body, re.MULTILINE)
    assert match, f"no {key} attribute"
    return match.group(1)


def _versions(root: Path) -> tuple[str, str]:
    terraform = _block_body(_strip_comments((root / "versions.tf").read_text()), r"terraform")
    aws = _block_body(terraform, r"aws\s*=")
    return _attr(terraform, "required_version"), _attr(aws, "version")


@EACH_ROOT
def test_root_files_exist(root):
    for name in EXPECTED_FILES:
        assert (root / name).is_file(), f"missing {name}"


@EACH_ROOT
def test_required_version_and_aws_pin_match_base(root):
    assert _versions(root) == _versions(BASE)
    terraform = _block_body(_source(root), r"terraform")
    aws = _block_body(terraform, r"aws\s*=")
    assert _attr(aws, "source") == '"hashicorp/aws"'


@EACH_ROOT
def test_s3_backend_is_partial_with_lockfile_and_encryption(root):
    backend = _block_body(_source(root), r'backend\s+"s3"')
    assert _attr(backend, "use_lockfile") == "true"
    assert _attr(backend, "encrypt") == "true"
    for key in ("bucket", "key", "region"):
        assert not re.search(rf"^\s*{key}\s*=", backend, re.MULTILINE), f"{key} is committed"


@EACH_ROOT
def test_provider_region_and_default_tags(root):
    provider = _block_body(_source(root), r'provider\s+"aws"')
    assert _attr(provider, "region") == "var.aws_region"
    tags = _block_body(provider, r"default_tags")
    assert _attr(tags, "project") == '"ai-systems-lab"'
    assert _attr(tags, "workstream") == '"01"'
    assert _attr(tags, "ttl") == "var.ttl"


def test_jobs_redrive_policy_targets_dlq_with_max_receive_count():
    jobs = _resource("aws_sqs_queue", "jobs")
    redrive = _block_body(jobs, r"redrive_policy\s*=\s*jsonencode\(")
    assert _attr(redrive, "deadLetterTargetArn") == "aws_sqs_queue.jobs_dlq.arn"
    assert _attr(redrive, "maxReceiveCount") == "var.max_receive_count"


def test_dlq_is_named_jobs_dlq():
    assert _attr(_resource("aws_sqs_queue", "jobs_dlq"), "name").endswith('jobs-dlq"')


def test_dlq_keeps_messages_longer_than_the_jobs_queue():
    # A redriven message keeps its original age, so an equal retention would drop it early.
    assert _attr(_resource("aws_sqs_queue", "jobs_dlq"), "message_retention_seconds") == "1209600"
    assert "message_retention_seconds" not in _resource("aws_sqs_queue", "jobs")


def test_max_receive_count_is_a_number_defaulting_to_3():
    body = _variable("max_receive_count", DATA)
    assert _attr(body, "type") == "number"
    assert _attr(body, "default") == "3"
    assert "max_receive_count" not in _source(PLATFORM) + _source(ROOT)


def test_both_queues_use_sqs_managed_sse():
    for name in ("jobs", "jobs_dlq"):
        assert _attr(_resource("aws_sqs_queue", name), "sqs_managed_sse_enabled") == "true", name


@pytest.mark.parametrize("queue", ["jobs", "jobs_dlq"])
def test_queue_policy_denies_insecure_transport_and_allows_nothing(queue):
    policy = _resource("aws_sqs_queue_policy", queue)
    assert _attr(policy, "queue_url") == f"aws_sqs_queue.{queue}.id"
    assert not re.search(r'"Allow"', policy), "queue policy must grant nothing"
    statement = _block_body(policy, r"Statement\s*=\s*\[\s*")
    assert _attr(statement, "Effect") == '"Deny"'
    assert _attr(statement, "Resource") == f"aws_sqs_queue.{queue}.arn"
    condition = _block_body(statement, r"Condition\s*=")
    secure = _block_body(condition, r"Bool\s*=")
    assert _attr(secure, "aws:SecureTransport") == '"false"'


@pytest.mark.parametrize("root", [PLATFORM, ROOT], ids=lambda root: root.name)
def test_inference_backend_allows_exactly_vllm_and_bedrock(root):
    validation = _block_body(_variable("inference_backend", root), r"validation")
    match = re.search(r"contains\(\s*\[([^\]]*)\]\s*,\s*var\.inference_backend\s*\)", validation)
    assert match, "inference_backend validation is not contains([...], var.inference_backend)"
    assert sorted(re.findall(r'"([^"]*)"', match.group(1))) == ["bedrock", "vllm"]


@EACH_ROOT
def test_ttl_validation_matches_base(root):
    ours = _block_body(_variable("ttl", root), r"validation")
    base = _block_body(_variable("ttl", BASE), r"validation")
    assert _attr(ours, "condition") == _attr(base, "condition")
    assert "YYYY-MM-DD" in _attr(ours, "error_message")


def test_network_inputs_are_passed_in_not_read_from_remote_state():
    assert _attr(_variable("vpc_id", PLATFORM), "type") == "string"
    for name, root in (
        ("vpc_id", PLATFORM),
        ("private_subnet_ids", PLATFORM),
        ("private_subnet_ids", ROOT),
    ):
        variable = _variable(name, root)
        assert not re.search(r"^\s*default\s*=", variable, re.MULTILINE), f"{root.name} {name}"
    for root in (PLATFORM, ROOT):
        assert _attr(_variable("private_subnet_ids", root), "type") == "list(string)"
        assert "terraform_remote_state" not in _source(root)
    # Everything that needs the VPC is in 01-platform.
    assert "vpc_id" not in _source(ROOT)


@EACH_ROOT
def test_aws_region_is_declared(root):
    assert _attr(_variable("aws_region", root), "type") == "string"


def test_data_outputs_are_exactly_the_expected_names_and_values():
    outputs = _strip_comments((DATA / "outputs.tf").read_text())
    # Pin names as well as values: later roots and scripts read these outputs by name.
    endpoint = "aws_prometheus_workspace.serving.prometheus_endpoint"
    expected = {
        "aws_region": "var.aws_region",
        "jobs_queue_url": "aws_sqs_queue.jobs.url",
        "jobs_queue_arn": "aws_sqs_queue.jobs.arn",
        "jobs_dlq_arn": "aws_sqs_queue.jobs_dlq.arn",
        "results_bucket_name": "aws_s3_bucket.results.id",
        "results_bucket_arn": "aws_s3_bucket.results.arn",
        "prometheus_workspace_arn": "aws_prometheus_workspace.serving.arn",
        "prometheus_endpoint": endpoint,
        "amp_query_endpoint": f'trimsuffix({endpoint}, "/")',
    }
    for name, value in expected.items():
        assert _attr(_block_body(outputs, rf'output\s+"{name}"'), "value") == value, name
    assert sorted(re.findall(r'output\s+"(\w+)"', _source(DATA))) == sorted(expected)


def test_platform_outputs_are_exactly_the_expected_names_and_values():
    outputs = _strip_comments((PLATFORM / "outputs.tf").read_text())
    # 01-serving uses the first six in place of the resources themselves and the rest in the
    # services' environments. What it does with them is checked in test_serving_network.py,
    # test_serving_iam.py and test_serving_observability.py.
    expected = {
        "inference_backend": "var.inference_backend",
        "private_subnet_ids": "var.private_subnet_ids",
        "ecs_cluster_arn": "aws_ecs_cluster.serving.arn",
        "service_security_group_id": "aws_security_group.admission.id",
        "admission_target_group_arn": "aws_lb_target_group.admission.arn",
        "gpu_asg_arn": "aws_autoscaling_group.gpu.arn",
        "gpu_asg_name": "aws_autoscaling_group.gpu.name",
        "vllm_base_url": '"http://${aws_lb.admission.dns_name}:8000"',
        "served_model_name": "var.served_model_name",
        "vllm_max_model_len": "var.vllm_max_model_len",
        "gpu_max_size": "var.gpu_max_size",
    }
    for name, value in expected.items():
        assert _attr(_block_body(outputs, rf'output\s+"{name}"'), "value") == value, name
    assert sorted(re.findall(r'output\s+"(\w+)"', _source(PLATFORM))) == sorted(expected)


def test_target_group_arn_is_handed_over_only_once_the_listener_exists():
    # ECS refuses a service whose target group has no listener, and the service is in a later
    # layer, so it can't depend on the listener itself.
    output = _block_body(_source(PLATFORM), r'output\s+"admission_target_group_arn"')
    assert _attr(output, "depends_on") == "[aws_lb_listener.http]"
    assert "aws_lb_listener" not in _source(ROOT)


def _files_with_open_cidr(root: Path) -> list[str]:
    # Raw text, comments included: the string counts anywhere in a .tf file.
    return [str(p) for p in _tf_files(root) if "0.0.0.0/0" in p.read_text()]


# The two allowed open CIDRs: HTTPS egress over the decided NAT path, from the admission
# tasks (#111) and from the GPU instance (#170). test_serving_network.py checks both are
# TCP 443 egress only. Nothing else in any layer of stage 01 may use it.
ALLOWED_OPEN_CIDRS = {
    "01-platform/alb.tf": 'resource "aws_vpc_security_group_egress_rule" "admission_https"',
    "01-platform/gpu.tf": 'resource "aws_vpc_security_group_egress_rule" "gpu_https"',
}


def test_only_the_admission_and_gpu_https_egress_rules_contain_open_cidr():
    layers = sorted(p for p in TERRAFORM.glob("01-*") if p.is_dir())
    assert {DATA, PLATFORM, ROOT} <= set(layers)
    found = []
    for layer in layers:
        assert _tf_files(layer), layer
        found += _files_with_open_cidr(layer)
    assert found == [str(TERRAFORM / name) for name in ALLOWED_OPEN_CIDRS]
    for file_name, header in ALLOWED_OPEN_CIDRS.items():
        text = (TERRAFORM / file_name).read_text()
        assert text.count("0.0.0.0/0") == 1, file_name
        start = text.index(header)
        end = text.index("\n}\n", start)
        assert start < text.index("0.0.0.0/0") < end, (
            f"0.0.0.0/0 in {file_name} is outside the allowed rule"
        )


def test_open_cidr_scan_covers_new_and_nested_files_and_comments(tmp_path):
    (tmp_path / "main.tf").write_text('resource "x" "y" {}\n')
    nested = tmp_path / "later" / "sg.tf"
    nested.parent.mkdir()
    nested.write_text('# cidr_blocks = ["0.0.0.0/0"]\n')
    assert _files_with_open_cidr(tmp_path) == [str(nested)]


@EACH_ROOT
def test_backend_example_uses_fake_bucket_and_its_own_state_key(root):
    text = _strip_comments((root / "backend.hcl.example").read_text())
    assert _attr(text, "bucket").startswith('"example-')
    assert _attr(text, "key") == f'"{root.name}/terraform.tfstate"'


@EACH_ROOT
def test_tfvars_example_holds_no_account_id(root):
    text = (root / "terraform.tfvars.example").read_text()
    assert not re.search(r"\b\d{12}\b", text), "looks like an AWS account id"


def test_tfvars_example_holds_only_fake_values():
    text = (PLATFORM / "terraform.tfvars.example").read_text()
    assert _attr(text, "vpc_id") == '"vpc-0123456789abcdef0"'
    subnets = re.findall(r'"([^"]*)"', _attr(text, "private_subnet_ids"))
    assert subnets == ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
    assert _attr(text, "inference_backend") in ('"vllm"', '"bedrock"')

"""Offline guards on the 01-serving root's .tf source: no terraform binary needed."""

import re
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
ROOT = TERRAFORM / "01-serving"
BASE = TERRAFORM / "base"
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


def _resource(resource_type: str, name: str) -> str:
    return _block_body(_source(), rf'resource\s+"{resource_type}"\s+"{name}"')


def _variable(name: str) -> str:
    return _block_body(_source(), rf'variable\s+"{name}"')


def _attr(body: str, key: str) -> str:
    """The right-hand side of `key = value` on one line of body (quoted keys allowed)."""
    match = re.search(rf'^\s*"?{re.escape(key)}"?\s*=\s*(.+?)\s*$', body, re.MULTILINE)
    assert match, f"no {key} attribute"
    return match.group(1)


def _versions(root: Path) -> tuple[str, str]:
    terraform = _block_body(_strip_comments((root / "versions.tf").read_text()), r"terraform")
    aws = _block_body(terraform, r"aws\s*=")
    return _attr(terraform, "required_version"), _attr(aws, "version")


def test_root_files_exist():
    for name in EXPECTED_FILES:
        assert (ROOT / name).is_file(), f"missing {name}"


def test_required_version_and_aws_pin_match_base():
    assert _versions(ROOT) == _versions(BASE)
    terraform = _block_body(_source(), r"terraform")
    aws = _block_body(terraform, r"aws\s*=")
    assert _attr(aws, "source") == '"hashicorp/aws"'


def test_s3_backend_is_partial_with_lockfile_and_encryption():
    backend = _block_body(_source(), r'backend\s+"s3"')
    assert _attr(backend, "use_lockfile") == "true"
    assert _attr(backend, "encrypt") == "true"
    for key in ("bucket", "key", "region"):
        assert not re.search(rf"^\s*{key}\s*=", backend, re.MULTILINE), f"{key} is committed"


def test_provider_region_and_default_tags():
    provider = _block_body(_source(), r'provider\s+"aws"')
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


def test_max_receive_count_is_a_number_defaulting_to_3():
    body = _variable("max_receive_count")
    assert _attr(body, "type") == "number"
    assert _attr(body, "default") == "3"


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


def test_inference_backend_allows_exactly_vllm_and_bedrock():
    validation = _block_body(_variable("inference_backend"), r"validation")
    match = re.search(r"contains\(\s*\[([^\]]*)\]\s*,\s*var\.inference_backend\s*\)", validation)
    assert match, "inference_backend validation is not contains([...], var.inference_backend)"
    assert sorted(re.findall(r'"([^"]*)"', match.group(1))) == ["bedrock", "vllm"]


def test_ttl_validation_matches_base():
    ours = _block_body(_variable("ttl"), r"validation")
    base = _block_body(_block_body(_source(BASE), r'variable\s+"ttl"'), r"validation")
    assert _attr(ours, "condition") == _attr(base, "condition")
    assert "YYYY-MM-DD" in _attr(ours, "error_message")


def test_network_inputs_are_passed_in_not_read_from_remote_state():
    assert _attr(_variable("vpc_id"), "type") == "string"
    assert _attr(_variable("private_subnet_ids"), "type") == "list(string)"
    for name in ("vpc_id", "private_subnet_ids"):
        assert not re.search(r"^\s*default\s*=", _variable(name), re.MULTILINE), name
    assert "terraform_remote_state" not in _source()


def test_aws_region_is_declared():
    assert _attr(_variable("aws_region"), "type") == "string"


def test_outputs_expose_jobs_queue_url_and_arn_and_dlq_arn():
    outputs = _strip_comments((ROOT / "outputs.tf").read_text())
    # Pin names as well as values: later roots and scripts read these outputs by name.
    expected = {
        "jobs_queue_url": "aws_sqs_queue.jobs.url",
        "jobs_queue_arn": "aws_sqs_queue.jobs.arn",
        "jobs_dlq_arn": "aws_sqs_queue.jobs_dlq.arn",
    }
    for name, value in expected.items():
        assert _attr(_block_body(outputs, rf'output\s+"{name}"'), "value") == value, name


def _files_with_open_cidr(root: Path) -> list[str]:
    # Raw text, comments included: the string counts anywhere in a .tf file.
    return [str(p) for p in _tf_files(root) if "0.0.0.0/0" in p.read_text()]


# The two allowed open CIDRs: HTTPS egress over the decided NAT path, from the admission
# tasks (#111) and from the GPU instance (#170). test_serving_network.py checks both are
# TCP 443 egress only. Nothing else may use it.
ALLOWED_OPEN_CIDRS = {
    "alb.tf": 'resource "aws_vpc_security_group_egress_rule" "admission_https"',
    "gpu.tf": 'resource "aws_vpc_security_group_egress_rule" "gpu_https"',
}


def test_only_the_admission_and_gpu_https_egress_rules_contain_open_cidr():
    assert _tf_files(ROOT)
    assert _files_with_open_cidr(ROOT) == [str(ROOT / name) for name in ALLOWED_OPEN_CIDRS]
    for file_name, header in ALLOWED_OPEN_CIDRS.items():
        text = (ROOT / file_name).read_text()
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


def test_backend_example_uses_fake_bucket_and_serving_state_key():
    text = _strip_comments((ROOT / "backend.hcl.example").read_text())
    assert _attr(text, "bucket").startswith('"example-')
    assert _attr(text, "key") == '"01-serving/terraform.tfstate"'


def test_tfvars_example_holds_only_fake_values():
    text = (ROOT / "terraform.tfvars.example").read_text()
    assert not re.search(r"\b\d{12}\b", text), "looks like an AWS account id"
    assert _attr(text, "vpc_id") == '"vpc-0123456789abcdef0"'
    subnets = re.findall(r'"([^"]*)"', _attr(text, "private_subnet_ids"))
    assert subnets == ["subnet-0123456789abcdef0", "subnet-0fedcba9876543210"]
    assert _attr(text, "inference_backend") in ('"vllm"', '"bedrock"')

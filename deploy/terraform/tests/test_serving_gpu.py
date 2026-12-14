"""Offline guards on 01-platform/gpu.tf: no terraform binary, AWS or network needed.

The test reads the IAM role, the launch template, the Auto Scaling group, the security group
and the variables out of the .tf source, and the outputs built on them. Each variable's
validation is turned into a Python check, so good and bad values run against the condition
that terraform evaluates.
"""

import math
import re
from collections.abc import Callable
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
ROOT = TERRAFORM / "01-platform"
GPU = ROOT / "gpu.tf"
USER_DATA = "templates/vllm-user-data.sh.tftpl"
OPEN_TO_CLOSE = {"{": "}", "[": "]", "(": ")"}

# Fictitious. The account id stands in for the example file's <account-id> placeholder.
ACCOUNT_ID = "000000000000"
REPOSITORY_URL = f"{ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com/lab/vllm"
REPOSITORY_ARN = f"arn:aws:ecr:us-east-1:{ACCOUNT_ID}:repository/lab/vllm"
DIGEST = "sha256:" + "0a1b2c3d" * 8
REVISION = "0123abcd" * 5

# A valid value for each string variable. Appending any of INJECTIONS must make it invalid.
STRINGS = {
    "gpu_instance_type": "g6.xlarge",
    "gpu_ami_id": "ami-0123456789abcdef0",
    "vllm_ecr_repository_url": REPOSITORY_URL,
    "vllm_ecr_repository_arn": REPOSITORY_ARN,
    "vllm_image_digest": DIGEST,
    "weights_bucket_name": "example-lab-weights",
    "weights_prefix": "models/lab-fictional-chat-7b",
    "model_revision": REVISION,
    "served_model_name": "lab-fictional-chat-7b",
}
NUMBER_DEFAULTS = {
    "gpu_root_volume_gb": 100,
    "vllm_max_model_len": 8192,
    "vllm_max_num_seqs": 8,
    "vllm_max_num_batched_tokens": 2048,
    "vllm_gpu_memory_utilization": 0.92,
    "gpu_max_size": 1,
    "gpu_desired": 0,
}
EXTRA_ARGS_DEFAULT = [
    "--language-model-only",
    "--default-chat-template-kwargs.enable_thinking=false",
]
REQUIRED = sorted(set(STRINGS) - {"gpu_instance_type"})
INJECTIONS = ("*", ":latest", ";", "; id", "$(id)", "`id`", "'", '"', "|id", "&", " ", "\n")


# ---------------------------------------------------------------------------
# A small reader for the HCL subset gpu.tf uses.
# ---------------------------------------------------------------------------


def _strip_comments(text: str) -> str:
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _source(path: Path = GPU) -> str:
    assert path.is_file(), f"missing {path}"
    return _strip_comments(path.read_text())


def _scan(text: str):
    """Yield (index, char, bracket depth) for each char outside a quoted string."""
    depth, in_string, escaped = 0, False, False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in OPEN_TO_CLOSE.values():
            depth -= 1
        yield i, ch, depth
        if ch in OPEN_TO_CLOSE:
            depth += 1


def _enclosed(text: str, start: int) -> str:
    """The text between the bracket at text[start] and its matching close."""
    assert text[start] in OPEN_TO_CLOSE, f"no bracket at {start}"
    for i, ch, depth in _scan(text[start:]):
        if depth == 0 and i > 0:
            assert ch == OPEN_TO_CLOSE[text[start]], f"mismatched bracket {ch}"
            return text[start + 1 : start + i]
    raise AssertionError("unbalanced brackets")


def _blocks(source: str, header: str) -> list[str]:
    """The body of every block whose header, at the start of a line, matches `header`."""
    matches = re.finditer(rf"(?m)^[ \t]*{header}\s*\{{", source)
    return [_enclosed(source, m.end() - 1) for m in matches]


def _block(source: str, header: str) -> str:
    blocks = _blocks(source, header)
    assert len(blocks) == 1, f"expected exactly one block matching {header!r}, got {len(blocks)}"
    return blocks[0]


def _entries(body: str) -> dict[str, str]:
    """The top-level `key = value` entries of a block or object body, nested blocks skipped."""
    cuts = [i for i, ch, depth in _scan(body) if depth == 0 and ch in "\n,"]
    entries = {}
    for start, end in zip([-1, *cuts], [*cuts, len(body)], strict=True):
        match = re.fullmatch(r"(\w+)\s*=\s*(.+)", body[start + 1 : end].strip(), re.DOTALL)
        if match:
            assert match[1] not in entries, f"duplicate key {match[1]}"
            entries[match[1]] = match[2].strip()
    return entries


def _items(value: str) -> list[str]:
    """The raw items of a `[a, b]` list."""
    body = _enclosed(value, 0)
    cuts = [i for i, ch, depth in _scan(body) if depth == 0 and ch == ","]
    bounds = zip([-1, *cuts], [*cuts, len(body)], strict=True)
    return [item for start, end in bounds if (item := body[start + 1 : end].strip())]


def _statements(policy: str) -> list[dict[str, str]]:
    """The statements of a `jsonencode({ ... })` policy document."""
    call = re.fullmatch(r"jsonencode\((\{.*\})\)", policy, re.DOTALL)
    assert call, policy
    document = _entries(_enclosed(call[1], 0))
    assert sorted(document) == ["Statement", "Version"]
    assert document["Version"] == '"2012-10-17"'
    return [_entries(_enclosed(statement, 0)) for statement in _items(document["Statement"])]


def _stage_source() -> str:
    """Every .tf file in every 01-* root."""
    paths = sorted(TERRAFORM.glob("01-*/*.tf"))
    roots = {path.parent.name for path in paths}
    assert {"01-data", "01-platform", "01-app"} <= roots, roots
    return "\n".join(_source(path) for path in paths)


def _launch_template() -> str:
    return _block(_source(), r'resource\s+"aws_launch_template"\s+"gpu"')


def _variable(name: str) -> str:
    return _block(_source(), rf'variable\s+"{name}"')


# ---------------------------------------------------------------------------
# Variable validations as Python checks.
# ---------------------------------------------------------------------------


def _accepts(name: str, **others: int) -> Callable[[str | int | float], bool]:
    """The variable's validation condition. Fails on any form it can't evaluate exactly.

    `others` sets a variable the condition refers to; its default is used otherwise.
    """
    condition = _entries(_block(_variable(name), "validation"))["condition"]
    var = rf"var\.{name}"
    if match := re.fullmatch(rf'can\(regex\("((?:[^"\\]|\\.)*)", {var}\)\)', condition):
        pattern = match[1].replace("\\\\", "\\")
        assert pattern.startswith("^") and pattern.endswith("$"), f"{name}: unanchored {pattern}"
        # Terraform's $ matches only at the very end. Python's also matches before a newline.
        anchored = re.compile(pattern[:-1] + r"\Z")
        return lambda value: bool(anchored.search(str(value)))
    if match := re.fullmatch(rf"{var} >= (0\.\d+) && {var} <= (0\.\d+)", condition):
        low, high = float(match[1]), float(match[2])
        return lambda value: low <= value <= high
    at_most = rf"(?: && {var} <= (?:(\d+)|var\.(\w+)))?"
    match = re.fullmatch(rf"{var} >= (\d+){at_most} && floor\({var}\) == {var}", condition)
    assert match, f"{name}: unrecognised condition {condition}"
    minimum, maximum = int(match[1]), math.inf
    if match[2]:
        maximum = int(match[2])
    elif match[3]:
        maximum = others.get(match[3], NUMBER_DEFAULTS[match[3]])
    return lambda value: minimum <= value <= maximum and math.floor(value) == value


def _extra_args_rules() -> tuple[Callable[[str], bool], Callable[[str], bool]]:
    """vllm_extra_args' two validations, each as a check of one entry: the entry is well
    formed, and it sets no argument that is already taken."""
    conditions = [
        re.sub(r"\s+", " ", _entries(body)["condition"])
        for body in _blocks(_variable("vllm_extra_args"), "validation")
    ]
    assert len(conditions) == 2, conditions

    shape = re.fullmatch(
        r'alltrue\(\[for arg in var\.vllm_extra_args : can\(regex\("(\^[^"\\]*)\$", arg\)\)\]\)',
        conditions[0],
    )
    assert shape, f"unrecognised condition {conditions[0]}"
    # Terraform's $ matches only at the very end. Python's also matches before a newline.
    pattern = re.compile(shape[1] + r"\Z")

    taken = re.fullmatch(
        r"alltrue\(\[ for arg in var\.vllm_extra_args : !anytrue\(\[ for taken in (\[.*\]) : "
        r'startswith\(taken, replace\(split\("=", arg\)\[0\], "_", "-"\)\) \]\) \]\)',
        conditions[1],
    )
    assert taken, f"unrecognised condition {conditions[1]}"
    names = [item.strip('"') for item in _items(taken[1])]

    def is_free(arg: str) -> bool:
        name = arg.split("=")[0].replace("_", "-")
        return not any(other.startswith(name) for other in names)

    return lambda arg: bool(pattern.search(arg)), is_free


def test_gpu_tf_declares_exactly_these_variables():
    names = re.findall(r'(?m)^variable\s+"(\w+)"', _source())
    assert sorted(names) == sorted([*STRINGS, *NUMBER_DEFAULTS, "vllm_extra_args"])


@pytest.mark.parametrize("name", STRINGS)
def test_string_variable_accepts_a_valid_value_and_rejects_anything_appended(name):
    assert _entries(_variable(name))["type"] == "string"
    accepts = _accepts(name)
    assert accepts(STRINGS[name])
    for injection in INJECTIONS:
        assert not accepts(STRINGS[name] + injection), injection
        assert not accepts(injection + STRINGS[name]), injection
    assert not accepts("")
    assert not accepts("*")


@pytest.mark.parametrize("name", REQUIRED)
def test_account_specific_variables_have_no_default(name):
    assert "default" not in _entries(_variable(name))


def test_instance_type_defaults_to_g6_xlarge():
    default = _entries(_variable("gpu_instance_type"))["default"]
    assert default == '"g6.xlarge"'
    assert _accepts("gpu_instance_type")(default.strip('"'))


@pytest.mark.parametrize("name", NUMBER_DEFAULTS)
def test_number_defaults_are_accepted(name):
    variable = _entries(_variable(name))
    # type = number is what rejects wildcards, tags and shell metacharacters here.
    assert variable["type"] == "number"
    assert float(variable["default"]) == NUMBER_DEFAULTS[name]
    assert _accepts(name)(NUMBER_DEFAULTS[name])


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("gpu_instance_type", "p5.48xlarge"),
        ("gpu_ami_id", "ami-01234567"),
        ("gpu_root_volume_gb", 75),
        ("vllm_ecr_repository_url", "000000000000.dkr.ecr.us-east-1.amazonaws.com/vllm"),
        ("weights_bucket_name", "abc"),
        ("weights_prefix", "models"),
        ("weights_prefix", "models/lab_fictional-chat-1.5/awq"),
        ("served_model_name", "lab/Fictional_Chat-1.5"),
        ("vllm_max_model_len", 1),
        ("vllm_max_num_seqs", 1),
        ("vllm_max_num_seqs", 256),
        ("vllm_max_num_batched_tokens", 512),
        ("vllm_max_num_batched_tokens", 32768),
        ("vllm_gpu_memory_utilization", 0.5),
        ("vllm_gpu_memory_utilization", 0.95),
        ("gpu_max_size", 4),
        ("gpu_desired", 1),
    ],
)
def test_variable_accepts(name, value):
    assert _accepts(name)(value)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("gpu_instance_type", "g6"),
        ("gpu_instance_type", "g6.*"),
        ("gpu_ami_id", "0123456789abcdef0"),
        ("gpu_ami_id", "ami-0123456"),
        ("gpu_ami_id", "ami-0123456789abcdef01"),
        ("gpu_ami_id", "ami-0123456G"),
        ("gpu_ami_id", "ami-0123ABCD"),
        ("gpu_root_volume_gb", 74),
        ("gpu_root_volume_gb", 75.5),
        ("gpu_root_volume_gb", 0),
        ("gpu_root_volume_gb", -100),
        ("vllm_ecr_repository_url", "registry.example.com/lab/vllm"),
        ("vllm_ecr_repository_url", f"https://{REPOSITORY_URL}"),
        ("vllm_ecr_repository_url", f"{REPOSITORY_URL}@{DIGEST}"),
        ("vllm_ecr_repository_arn", f"arn:aws:ecr:us-east-1:{ACCOUNT_ID}:repository/*"),
        ("vllm_ecr_repository_arn", f"arn:aws:ecr:*:{ACCOUNT_ID}:repository/lab/vllm"),
        ("vllm_ecr_repository_arn", "arn:aws:ecr:us-east-1:*:repository/lab/vllm"),
        ("vllm_ecr_repository_arn", "arn:aws:s3:::example-lab-weights"),
        ("vllm_image_digest", "latest"),
        ("vllm_image_digest", DIGEST.removeprefix("sha256:")),
        ("vllm_image_digest", DIGEST[:-1]),
        ("vllm_image_digest", DIGEST + "0"),
        ("vllm_image_digest", DIGEST.upper()),
        ("weights_bucket_name", "ab"),
        ("weights_bucket_name", "a" * 64),
        ("weights_bucket_name", "Example-Lab-Weights"),
        ("weights_bucket_name", "s3://example-lab-weights"),
        ("weights_bucket_name", "example-lab-weights/models"),
        ("weights_prefix", "/models"),
        ("weights_prefix", "models/"),
        ("weights_prefix", "/"),
        ("weights_prefix", ".."),
        ("weights_prefix", "../models"),
        ("weights_prefix", "models/../other"),
        ("weights_prefix", "models/.."),
        ("weights_prefix", "models//other"),
        ("weights_prefix", "models/*/other"),
        ("model_revision", "main"),
        ("model_revision", "v1.0"),
        ("model_revision", REVISION[:-1]),
        ("model_revision", REVISION + "0"),
        ("model_revision", REVISION.upper()),
        ("model_revision", "g" * 40),
        ("served_model_name", "lab chat"),
        ("served_model_name", "lab:latest"),
        ("served_model_name", "lab$(id)chat"),
        ("vllm_max_model_len", 0),
        ("vllm_max_model_len", -1),
        ("vllm_max_model_len", 4096.5),
        ("vllm_max_num_seqs", 0),
        ("vllm_max_num_seqs", 257),
        ("vllm_max_num_seqs", 8.5),
        ("vllm_max_num_batched_tokens", 511),
        ("vllm_max_num_batched_tokens", 32769),
        ("vllm_max_num_batched_tokens", 2048.5),
        ("vllm_gpu_memory_utilization", 0.49),
        ("vllm_gpu_memory_utilization", 0.96),
        ("gpu_max_size", 0),
        ("gpu_max_size", 5),
        ("gpu_max_size", 1.5),
        ("gpu_desired", -1),
        ("gpu_desired", 0.5),
        ("gpu_desired", 2),
    ],
)
def test_variable_rejects(name, value):
    assert not _accepts(name)(value)


def test_extra_args_default_to_text_only_without_thinking():
    variable = _entries(_variable("vllm_extra_args"))
    assert variable["type"] == "list(string)"
    assert [item.strip('"') for item in _items(variable["default"])] == EXTRA_ARGS_DEFAULT


@pytest.mark.parametrize(
    "arg",
    [
        *EXTRA_ARGS_DEFAULT,
        "--dtype=float16",
        "--tokenizer=/model/Example_v1.5",
        "--enable_prefix_caching",
        "--max-logprobs=5",
    ],
)
def test_extra_arg_is_accepted(arg):
    well_formed, is_free = _extra_args_rules()
    assert well_formed(arg)
    assert is_free(arg)


@pytest.mark.parametrize(
    "arg",
    [
        "--dtype float16",
        "--dtype=float16 --port",
        " --dtype",
        "--dtype ",
        "--dtype='float16'",
        '--dtype="float16"',
        "--dtype=$(id)",
        "--dtype=$HOME",
        "--dtype=`id`",
        "--dtype;id",
        "--dtype=float16;",
        "--dtype=a&b",
        "--dtype=a|b",
        "--dtype=a\\b",
        "--dtype\n",
        "--dtype=float16\n",
        "--dtype=float16\nid",
        "dtype=float16",
        "-dtype",
        "--",
        "--=float16",
        "---dtype",
        "--Dtype",
        "--dtype=",
        "--dtype=a=b",
        "",
    ],
)
def test_malformed_extra_arg_is_rejected(arg):
    well_formed, _ = _extra_args_rules()
    assert not well_formed(arg)


@pytest.mark.parametrize(
    "arg",
    [
        "--max-model-len=4096",
        "--max-num-seqs=64",
        "--max-num-batched-tokens=4096",
        "--gpu-memory-utilization=0.99",
        "--port=9000",
        "--revision=main",
        "--served-model-name=other",
        "--port",
        # Other spellings a parser may take for --max-num-seqs.
        "--max_num_seqs=64",
        "--max-num-s=64",
    ],
)
def test_extra_arg_cannot_set_what_is_set_elsewhere(arg):
    well_formed, is_free = _extra_args_rules()
    assert well_formed(arg), "only the second rule rejects it"
    assert not is_free(arg)


def test_gpu_desired_is_limited_by_gpu_max_size():
    accepts = _accepts("gpu_desired", gpu_max_size=3)
    assert accepts(3)
    assert not accepts(4)


def test_size_descriptions_warn_about_cost_and_the_autoscaler():
    desired = _entries(_variable("gpu_desired"))["description"]
    for needed in ("first created", "above 0 starts paid GPU instances", "autoscaler"):
        assert needed in desired, needed
    maximum = _entries(_variable("gpu_max_size"))["description"]
    assert "autoscaler's own maximum must not be larger" in maximum


def test_ami_description_says_what_the_ami_must_contain():
    description = _entries(_variable("gpu_ami_id"))["description"]
    for needed in ("Docker", "NVIDIA driver", "container toolkit", "AWS CLI v2"):
        assert needed in description, needed


# ---------------------------------------------------------------------------
# Instance role, its one inline policy and the instance profile
# ---------------------------------------------------------------------------

# The only statements that may use Resource "*", and why.
STAR_RESOURCE_ALLOWED = [
    # GetAuthorizationToken has no resource-level permissions, so AWS accepts only "*".
    ["ecr:GetAuthorizationToken"],
    # Session Manager's channel actions have none either.
    [
        "ssmmessages:CreateControlChannel",
        "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel",
        "ssmmessages:OpenDataChannel",
    ],
]


def _grants() -> list[tuple[list[str], list[str]]]:
    """(sorted actions, raw resources) of each statement in the gpu role's inline policy."""
    policy = _entries(_block(_source(), r'resource\s+"aws_iam_role_policy"\s+"gpu"'))
    assert policy["role"] == "aws_iam_role.gpu.id"
    grants = []
    for statement in _statements(policy["policy"]):
        # Plain allows only: no NotAction or NotResource.
        assert sorted(statement) == ["Action", "Effect", "Resource", "Sid"]
        assert statement["Effect"] == '"Allow"'
        actions = sorted(action.strip('"') for action in _items(statement["Action"]))
        grants.append((actions, _items(statement["Resource"])))
    return grants


def _grant_of(action: str) -> tuple[list[str], list[str]]:
    """The one statement that grants `action`."""
    matches = [grant for grant in _grants() if action in grant[0]]
    assert len(matches) == 1, f"{action}: {matches}"
    return matches[0]


def test_gpu_role_trusts_only_ec2():
    role = _entries(_block(_source(), r'resource\s+"aws_iam_role"\s+"gpu"'))
    (statement,) = _statements(role["assume_role_policy"])
    # No Condition: AWS doesn't document aws:SourceAccount for EC2 instance roles, and one
    # that never matches would leave the instance without credentials.
    assert sorted(statement) == ["Action", "Effect", "Principal"]
    assert statement["Effect"] == '"Allow"'
    assert statement["Action"] == '"sts:AssumeRole"'
    assert _entries(_enclosed(statement["Principal"], 0)) == {"Service": '"ec2.amazonaws.com"'}


def test_gpu_role_has_five_statements_and_two_allowed_star_resources():
    grants = _grants()
    assert len(grants) == 5
    assert [action for actions, _ in grants for action in actions if "*" in action] == []
    starred = [(actions, resources) for actions, resources in grants if '"*"' in resources]
    assert sorted(starred) == [(actions, ['"*"']) for actions in STAR_RESOURCE_ALLOWED]


def test_gpu_role_pulls_only_the_vllm_repository():
    assert _grant_of("ecr:BatchGetImage") == (
        ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
        ["var.vllm_ecr_repository_arn"],
    )


def test_gpu_role_reads_only_the_pinned_revision_of_the_weights():
    key = "${var.weights_prefix}/${var.model_revision}/*"
    arn = f'"arn:${{local.gpu_partition}}:s3:::${{var.weights_bucket_name}}/{key}"'
    assert _grant_of("s3:GetObject") == (["s3:GetObject"], [arn])
    partition = _entries(_block(_source(), "locals"))["gpu_partition"]
    assert partition == 'split(":", var.vllm_ecr_repository_arn)[1]'


def test_gpu_role_reports_status_only_for_instances_in_this_account_and_region():
    account = "${data.aws_caller_identity.current.account_id}"
    arn = f'"arn:${{local.gpu_partition}}:ec2:${{var.aws_region}}:{account}:instance/*"'
    assert _grant_of("ssm:UpdateInstanceInformation") == (["ssm:UpdateInstanceInformation"], [arn])


def test_gpu_role_cannot_list_buckets_or_read_parameters():
    granted = [action for actions, _ in _grants() for action in actions]
    assert "s3:ListBucket" not in granted
    assert [action for action in granted if action.startswith("ssm:GetParameter")] == []


def test_no_layer_has_a_managed_policy_or_attachment():
    # AmazonSSMManagedInstanceCore would let the instance read every SSM parameter.
    stage = _stage_source()
    assert "aws_iam_role_policy_attachment" not in stage
    assert "managed_policy_arns" not in stage


def test_launch_template_uses_the_profile_that_wraps_the_gpu_role():
    profile = _entries(_block(_source(), r'resource\s+"aws_iam_instance_profile"\s+"gpu"'))
    assert profile["role"] == "aws_iam_role.gpu.name"
    assert _entries(_block(_launch_template(), "iam_instance_profile")) == {
        "name": "aws_iam_instance_profile.gpu.name"
    }


# ---------------------------------------------------------------------------
# Launch template
# ---------------------------------------------------------------------------


def test_template_holds_only_the_expected_settings():
    # Anything else needs a decision first: spot capacity, for example, or
    # vpc_security_group_ids, which AWS refuses next to network_interfaces.
    body = _launch_template()
    assert sorted(_entries(body)) == [
        "description",
        "image_id",
        "instance_type",
        "name",
        "tags",
        "update_default_version",
        "user_data",
    ]
    blocks = [m[1] for m in re.finditer(r"(?m)^  (\w+)\s*\{", body)]
    assert sorted(blocks) == [
        "block_device_mappings",
        "iam_instance_profile",
        "metadata_options",
        "network_interfaces",
        "tag_specifications",
        "tag_specifications",
    ]


def test_instance_settings_come_from_variables():
    template = _entries(_launch_template())
    assert template["image_id"] == "var.gpu_ami_id"
    assert template["instance_type"] == "var.gpu_instance_type"
    assert not re.search(r"\bami-[0-9a-f]{8}", GPU.read_text())


def test_metadata_is_imdsv2_only_with_hop_limit_1():
    assert _entries(_block(_launch_template(), "metadata_options")) == {
        "http_endpoint": '"enabled"',
        "http_tokens": '"required"',
        "http_put_response_hop_limit": "1",
    }


def test_root_volume_is_encrypted_gp3_and_deleted_on_termination():
    mapping = _block(_launch_template(), "block_device_mappings")
    assert _entries(mapping) == {"device_name": '"/dev/xvda"'}
    assert _entries(_block(mapping, "ebs")) == {
        "volume_type": '"gp3"',
        "volume_size": "var.gpu_root_volume_gb",
        "encrypted": "true",
        "delete_on_termination": "true",
    }


def test_new_template_versions_become_the_default():
    assert _entries(_launch_template())["update_default_version"] == "true"


def test_one_private_network_interface_with_the_gpu_group():
    assert _entries(_block(_launch_template(), "network_interfaces")) == {
        "associate_public_ip_address": "false",
        "security_groups": "[aws_security_group.gpu.id]",
        "delete_on_termination": "true",
    }


def test_template_has_no_key_pair():
    assert "key_name" not in _source()


def test_instances_and_volumes_get_the_shared_tags():
    specs = [_entries(body) for body in _blocks(_launch_template(), "tag_specifications")]
    assert sorted(spec["resource_type"] for spec in specs) == ['"instance"', '"volume"']
    assert {spec["tags"] for spec in specs} == {"local.gpu_instance_tags"}

    tags = _entries(_enclosed(_entries(_block(_source(), "locals"))["gpu_instance_tags"], 0))
    assert tags.pop("Name") == '"${local.name}-gpu"'
    # The rest repeats the provider's default_tags, which don't reach these resources.
    default_tags = _block(_source(ROOT / "providers.tf"), "default_tags")
    assert tags == _entries(_enclosed(_entries(default_tags)["tags"], 0))
    assert sorted(tags) == ["project", "ttl", "workstream"]


def test_user_data_is_the_base64_rendered_template():
    user_data = _entries(_launch_template())["user_data"]
    call = re.fullmatch(
        r'base64encode\(templatefile\("\$\{path\.module\}/([^"]+)", (\{.*\})\)\)',
        user_data,
        re.DOTALL,
    )
    assert call, user_data
    assert call[1] == USER_DATA
    # templatefile() fails on a missing name and ignores an extra one, so compare exactly.
    template = (ROOT / USER_DATA).read_text().replace("$${", "")
    names = set(re.findall(r"\$\{(\w+)\}", template))
    assert _entries(_enclosed(call[2], 0)) == {
        **{name: f"var.{name}" for name in names},
        "vllm_extra_args": 'join(" ", var.vllm_extra_args)',
    }


# ---------------------------------------------------------------------------
# Auto Scaling group and the outputs the services use
# ---------------------------------------------------------------------------


def _auto_scaling_group() -> str:
    return _block(_source(), r'resource\s+"aws_autoscaling_group"\s+"gpu"')


def test_stage_has_one_auto_scaling_group_and_no_other_way_to_start_instances():
    stage = _stage_source()
    assert re.findall(r'resource\s+"aws_autoscaling_group"\s+"(\w+)"', stage) == ["gpu"]
    others = r'"(aws_instance|aws_spot_\w+|aws_ec2_fleet|aws_autoscaling_(?!group")\w+)"'
    assert re.findall(rf"resource\s+{others}", stage) == []


def test_auto_scaling_group_holds_exactly_the_expected_settings():
    assert _entries(_auto_scaling_group()) == {
        "name": '"${local.name}-gpu"',
        "vpc_zone_identifier": "var.private_subnet_ids",
        "min_size": "0",
        "max_size": 'var.inference_backend == "vllm" ? var.gpu_max_size : 0',
        "desired_capacity": 'var.inference_backend == "vllm" ? var.gpu_desired : 0',
        "target_group_arns": "[aws_lb_target_group.vllm.arn]",
        "health_check_type": '"EC2"',
        "wait_for_capacity_timeout": '"0"',
        # First boot is not retried, so the instance's permissions and egress come first.
        "depends_on": "[aws_iam_role_policy.gpu, aws_vpc_security_group_egress_rule.gpu_https]",
    }
    blocks = re.findall(r'(?m)^  (\w+(?: "\w+")?)\s*\{', _auto_scaling_group())
    assert sorted(blocks) == ['dynamic "tag"', "launch_template", "lifecycle"]


def test_auto_scaling_group_uses_the_latest_version_of_the_launch_template():
    assert _entries(_block(_auto_scaling_group(), "launch_template")) == {
        "id": "aws_launch_template.gpu.id",
        "version": "aws_launch_template.gpu.latest_version",
    }


def test_terraform_ignores_only_the_desired_count():
    lifecycle = _entries(_block(_auto_scaling_group(), "lifecycle"))
    assert list(lifecycle) == ["ignore_changes"]
    assert _items(lifecycle["ignore_changes"]) == ["desired_capacity"]


def test_auto_scaling_group_has_every_shared_tag_and_does_not_propagate_it():
    tag = _block(_auto_scaling_group(), r'dynamic\s+"tag"')
    assert _entries(tag) == {"for_each": "local.gpu_instance_tags"}
    assert _entries(_block(tag, "content")) == {
        "key": "tag.key",
        "value": "tag.value",
        "propagate_at_launch": "false",
    }


def test_outputs_give_the_group_name_and_the_vllm_base_url():
    outputs = _source(ROOT / "outputs.tf")
    values = {
        name: _entries(_block(outputs, rf'output\s+"{name}"'))
        for name in ("gpu_asg_name", "vllm_base_url")
    }
    assert values["gpu_asg_name"]["value"] == "aws_autoscaling_group.gpu.name"
    assert "LAB_ASG_NAME" in values["gpu_asg_name"]["description"]
    assert values["vllm_base_url"]["value"] == '"http://${aws_lb.admission.dns_name}:8000"'
    assert "LAB_VLLM_BASE_URL" in values["vllm_base_url"]["description"]


# ---------------------------------------------------------------------------
# Security group
# ---------------------------------------------------------------------------


def test_gpu_group_has_only_the_alb_ingress_and_the_https_egress_rule():
    # Every layer, so a rule on this group in another file is seen too.
    stage = _stage_source()
    group = _block(stage, r'resource\s+"aws_security_group"\s+"gpu"')
    assert not re.search(r"\b(ingress|egress)\b\s*[={]", group), "inline rules on the group"

    headers = re.finditer(r'(?m)^resource\s+"(aws_\w*security_group\w*_rule)"\s+"(\w+)"\s*', stage)
    on_gpu = {
        (m[1], m[2]): entries
        for m in headers
        if (entries := _entries(_enclosed(stage, m.end())))["security_group_id"]
        == "aws_security_group.gpu.id"
    }
    for rule in on_gpu.values():
        assert rule.pop("description").strip('"')
    assert on_gpu == {
        ("aws_vpc_security_group_ingress_rule", "gpu_from_alb"): {
            "security_group_id": "aws_security_group.gpu.id",
            "ip_protocol": '"tcp"',
            "from_port": "8000",
            "to_port": "8000",
            "referenced_security_group_id": "aws_security_group.alb.id",
        },
        ("aws_vpc_security_group_egress_rule", "gpu_https"): {
            "security_group_id": "aws_security_group.gpu.id",
            "ip_protocol": '"tcp"',
            "from_port": "443",
            "to_port": "443",
            "cidr_ipv4": '"0.0.0.0/0"',
        },
    }


# ---------------------------------------------------------------------------
# Whole file and example inputs
# ---------------------------------------------------------------------------


def test_gpu_tf_has_no_credentials_endpoints_or_account_ids():
    text = GPU.read_text()  # raw, comments included
    assert not re.search(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", text)
    assert not re.search(r"access_key|secret_key|session_token|password", text, re.IGNORECASE)
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", text)
    assert not re.search(r"https?://|endpoint_url", text)
    # The role's trust policy names a service principal, which is not an endpoint.
    assert re.findall(r"[\w.-]*amazonaws\.com[\w.]*", text) == ["ec2.amazonaws.com"]
    assert re.findall(r"\d+\.\d+\.\d+\.\d+", text) == ["0.0.0.0"], "only the egress CIDR"


def test_example_values_satisfy_the_validations():
    example = _entries(_source(ROOT / "terraform.tfvars.example"))
    assert sorted(set(REQUIRED) - set(example)) == []
    # No account id is committed, so the two ECR values carry the file's <account-id>
    # placeholder. Filling it in is the only change they need.
    with_placeholder = [name for name in REQUIRED if "<" in example[name]]
    assert with_placeholder == ["vllm_ecr_repository_arn", "vllm_ecr_repository_url"]
    for name in REQUIRED:
        value = example[name].strip('"').replace("<account-id>", ACCOUNT_ID)
        assert _accepts(name)(value), f"{name} = {value}"


def test_commented_example_values_are_the_defaults():
    text = (ROOT / "terraform.tfvars.example").read_text()
    shown = dict(re.findall(r'(?m)^# ((?:gpu|vllm)_\w+)\s*= "?([\w.]+)', text))
    assert shown == {
        name: _entries(_variable(name))["default"].strip('"')
        for name in ("gpu_instance_type", *NUMBER_DEFAULTS)
    }
    assert re.search(r"(?m)^# gpu_desired\s*= 0 # above 0 costs money", text)
    extra_args = _entries(_variable("vllm_extra_args"))["default"]
    assert f"\n# vllm_extra_args = {extra_args}\n" in text

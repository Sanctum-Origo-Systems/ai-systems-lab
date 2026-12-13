"""Offline guards on how stage 01 is split into layers: no terraform binary needed.

Each layer is a root with its own state. layers.toml holds their apply order, and a layer
receives an earlier layer's output by declaring a variable of the same name.
"""

import re
import tomllib
from collections import Counter
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
REPO = TERRAFORM.parent.parent
ROOTS = sorted({path.parent for path in TERRAFORM.glob("01-*/*.tf")})
DATA = TERRAFORM / "01-data"
PLATFORM = TERRAFORM / "01-platform"
SERVING = TERRAFORM / "01-serving"
# (from, to) -> every name that passes between the two layers.
HANDED_OVER = {
    (DATA, PLATFORM): {"aws_region"},
    (DATA, SERVING): {
        "aws_region",
        "jobs_queue_arn",
        "jobs_queue_url",
        "results_bucket_arn",
        "results_bucket_name",
        "prometheus_workspace_arn",
        "prometheus_endpoint",
    },
    (PLATFORM, SERVING): {
        "inference_backend",
        "private_subnet_ids",
        "ecs_cluster_arn",
        "service_security_group_id",
        "admission_target_group_arn",
        "gpu_asg_arn",
        "gpu_asg_name",
        "gpu_max_size",
        "vllm_base_url",
        "served_model_name",
        "vllm_max_model_len",
    },
}
# The type of each handed-over variable that isn't a string.
TYPES = {
    "private_subnet_ids": r"list\(string\)",
    "gpu_max_size": "number",
    "vllm_max_model_len": "number",
}
HANDOFFS = [
    pytest.param(source, target, name, id=f"{source.name}-{target.name}-{name}")
    for (source, target), names in HANDED_OVER.items()
    for name in sorted(names)
]


def _strip_comments(text: str) -> str:
    """text without comment lines and blank lines."""
    lines = text.splitlines()
    return "\n".join(x for x in lines if x.strip() and not x.lstrip().startswith(("#", "//")))


def _source(root: Path) -> str:
    return "\n".join(_strip_comments(path.read_text()) for path in sorted(root.glob("*.tf")))


def _names(root: Path, kind: str) -> list[str]:
    """The names of every `variable` or `output` block in a root."""
    return re.findall(rf'(?m)^{kind}\s+"(\w+)"', _source(root))


def _top_level_block(root: Path, header: str) -> str:
    """The one top-level block whose header matches. `terraform fmt` puts its end at column 0."""
    blocks = re.findall(rf"(?ms)^{header}\s*\{{$.*?^\}}$", _source(root))
    assert len(blocks) == 1, f"{root.name}: {len(blocks)} blocks match {header!r}"
    return blocks[0]


def _resource_addresses(root: Path) -> list[tuple[str, str]]:
    return re.findall(r'(?m)^resource\s+"(\w+)"\s+"(\w+)"', _source(root))


# ---------------------------------------------------------------------------
# Layers and their shared settings
# ---------------------------------------------------------------------------


def test_layers_toml_lists_exactly_the_roots_that_exist():
    layers = tomllib.loads((TERRAFORM / "layers.toml").read_text())
    assert list(layers) == ["workstreams"]
    # Apply order: each layer takes variables from the outputs of the layers before it.
    assert layers["workstreams"] == {"01": ["data", "platform", "serving"]}
    assert sorted(f"01-{layer}" for layer in layers["workstreams"]["01"]) == [
        root.name for root in ROOTS
    ]


@pytest.mark.parametrize("header", ["terraform", r'provider\s+"aws"'])
def test_every_root_has_the_same_pins_backend_provider_and_default_tags(header):
    # The terraform block holds the version pins and the backend block, the provider block
    # the region and the default tags.
    blocks = {root.name: _top_level_block(root, header) for root in ROOTS}
    assert set(blocks.values()) == {blocks[SERVING.name]}


def test_every_root_names_its_resources_the_same_way():
    for root in ROOTS:
        names = re.findall(r'(?m)^locals \{\n  name = "([^"]*)"\n\}$', _source(root))
        assert names == ["ai-systems-lab-01"], root.name
    workspace = _top_level_block(DATA, r'resource\s+"aws_prometheus_workspace"\s+"serving"')
    assert re.search(r"(?m)^  alias\s*=\s*local\.name$", workspace)


def test_every_root_locks_the_same_provider():
    locks = {(root / ".terraform.lock.hcl").read_text() for root in ROOTS}
    assert len(locks) == 1


def test_every_root_has_its_own_state_key():
    for root in ROOTS:
        example = (root / "backend.hcl.example").read_text()
        keys = re.findall(r'(?m)^key\s*=\s*"([^"]*)"$', example)
        assert keys == [f"{root.name}/terraform.tfstate"]


def test_no_resource_is_declared_in_two_roots():
    found = {root.name: _resource_addresses(root) for root in ROOTS}
    assert all(found.values()), found
    counts = Counter(address for addresses in found.values() for address in addresses)
    assert [address for address, count in counts.items() if count > 1] == []


def test_every_root_refers_only_to_what_it_declares():
    # A name that is now in another layer must be a variable here. Only terraform validate
    # would catch it otherwise, and that needs the provider.
    for root in ROOTS:
        source = _source(root)
        resources = set(_resource_addresses(root))
        used = set(re.findall(r'(?<![\w."])(aws_\w+)\.(\w+)', source))
        assert used <= resources, (root.name, used - resources)
        data = set(re.findall(r'(?m)^data\s+"(\w+)"\s+"(\w+)"', source))
        used = set(re.findall(r"\bdata\.(aws_\w+)\.(\w+)", source))
        assert used == data, (root.name, used ^ data)
        variables = set(_names(root, "variable"))
        used = set(re.findall(r"\bvar\.(\w+)", source))
        assert used == variables, (root.name, used ^ variables)


def test_the_cluster_and_network_are_in_platform_and_the_services_in_serving():
    types = {root.name: {kind for kind, _ in _resource_addresses(root)} for root in ROOTS}
    moved = r"aws_(lb|security_group|vpc_security_group|launch_template|autoscaling|ecs_cluster)"
    for kind in types["01-data"] | types["01-serving"]:
        assert not re.match(moved, kind), kind
    for kind in types["01-data"] | types["01-platform"]:
        assert kind not in ("aws_ecs_service", "aws_ecs_task_definition"), kind


# ---------------------------------------------------------------------------
# The handoff
# ---------------------------------------------------------------------------


def test_no_root_reads_remote_state():
    files = [p for p in TERRAFORM.rglob("*.tf") if ".terraform" not in p.parts]
    assert {root / "main.tf" for root in (*ROOTS, TERRAFORM / "base")} <= set(files)
    readers = [p for p in files if "terraform_remote_state" in _strip_comments(p.read_text())]
    assert readers == []


@pytest.mark.parametrize(
    ("source", "target"),
    HANDED_OVER,
    ids=lambda root: root.name,
)
def test_exactly_the_expected_names_pass_between_two_layers(source, target):
    passed = set(_names(source, "output")) & set(_names(target, "variable"))
    assert passed == HANDED_OVER[source, target]


def test_no_output_is_in_two_layers():
    # tf_layers.py refuses a name that two earlier layers both output.
    counts = Counter(name for root in ROOTS for name in _names(root, "output"))
    assert [name for name, count in counts.items() if count > 1] == []


@pytest.mark.parametrize(("source", "target", "name"), HANDOFFS)
def test_handed_over_names_are_not_in_the_example(source, target, name):
    # Commented-out settings count too: the example must not suggest setting them.
    example = (target / "terraform.tfvars.example").read_text()
    assert not re.search(rf"(?m)^\s*#?\s*{name}\s*=", example)


@pytest.mark.parametrize(("source", "target", "name"), HANDOFFS)
def test_handed_over_variables_are_required_and_name_their_source(source, target, name):
    variable = _top_level_block(target, rf'variable\s+"{name}"')
    assert re.search(rf"(?m)^  type\s*=\s*{TYPES.get(name, 'string')}$", variable)
    # aws_region alone keeps a default: terraform test and validate run without the handoff.
    has_default = re.search(r"(?m)^\s*default\s*=", variable) is not None
    assert has_default == (name == "aws_region")
    (description,) = re.findall(r'(?m)^  description\s*=\s*"(.*)"$', variable)
    assert source.name in description


# Fictitious values: what each variable must accept, then what it must refuse.
QUEUE = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
BUCKET = "arn:aws:s3:::ai-systems-lab-01-results-example"
WORKSPACE = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef"
ENDPOINT = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-example/"
CLUSTER = "arn:aws:ecs:us-east-1:111111111111:cluster/ai-systems-lab-01"
GROUP = "sg-0123456789abcdef0"
BALANCING = "arn:aws:elasticloadbalancing:us-east-1:111111111111"
TARGETS = f"{BALANCING}:targetgroup/ai-systems-lab-01-admission/0123456789abcdef"
SCALING = "arn:aws:autoscaling:us-east-1:111111111111:autoScalingGroup"
ASG_ID = "0a1b2c3d-0000-4000-8000-000000000000"
ASG = f"{SCALING}:{ASG_ID}:autoScalingGroupName/ai-systems-lab-01-gpu"
QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/111111111111/ai-systems-lab-01-jobs"
VLLM_URL = "http://internal-ai-systems-lab-01-admission.example.com:8000"
VALUES = {
    "gpu_asg_name": (
        ["ai-systems-lab-01-gpu"],
        ["", "*", ASG, "ai-systems-lab-01-*", "ai-systems-lab-01 gpu"],
    ),
    "vllm_base_url": (
        [VLLM_URL],
        ["", "http://", f"{VLLM_URL}/", f"{VLLM_URL}/v1", VLLM_URL.removesuffix(":8000")],
    ),
    "served_model_name": (
        ["lab-fictional-chat-7b", "lab/Fictional_Chat-1.5"],
        ["", "*", "lab chat", "lab:latest"],
    ),
    "jobs_queue_url": (
        [QUEUE_URL],
        ["", "*", QUEUE, f"{QUEUE_URL}*", f"{QUEUE_URL}/", QUEUE_URL.replace("https", "http")],
    ),
    "results_bucket_name": (
        ["ai-systems-lab-01-results-example"],
        ["", "*", "ab", BUCKET, "s3://ai-systems-lab-01-results-example", "example-results/jobs"],
    ),
    "ecs_cluster_arn": (
        [CLUSTER, CLUSTER.replace("arn:aws:", "arn:aws-us-gov:")],
        [
            "",
            "*",
            TARGETS,
            f"{CLUSTER}*",
            f"{CLUSTER}?",
            "arn:aws:ecs:us-east-1:111111111111:cluster/*",
            CLUSTER.replace("us-east-1", "*"),
            CLUSTER.replace("cluster/", "service/"),
        ],
    ),
    "service_security_group_id": (
        [GROUP, "sg-01234567"],
        ["", "*", "sg-", "sg-*", f"{GROUP}*", GROUP.upper(), "subnet-0123456789abcdef0"],
    ),
    "admission_target_group_arn": (
        [TARGETS, TARGETS.replace("arn:aws:", "arn:aws-us-gov:")],
        [
            "",
            "*",
            CLUSTER,
            f"{TARGETS}*",
            f"{BALANCING}:targetgroup/*",
            f"{BALANCING}:targetgroup/*/0123456789abcdef",
            f"{BALANCING}:loadbalancer/app/ai-systems-lab-01-admission/0123456789abcdef",
        ],
    ),
    "gpu_asg_arn": (
        [ASG, ASG.replace("arn:aws:", "arn:aws-us-gov:")],
        [
            "",
            "*",
            CLUSTER,
            f"{ASG}*",
            f"{ASG}?",
            ASG.replace(ASG_ID, "*"),
            ASG.replace("ai-systems-lab-01-gpu", "*"),
            ASG.replace("111111111111", "*"),
        ],
    ),
    "jobs_queue_arn": (
        [QUEUE, QUEUE.replace("arn:aws:", "arn:aws-us-gov:")],
        ["", "*", BUCKET, f"{QUEUE}*", f"{QUEUE}?", QUEUE.replace("111111111111", "*")],
    ),
    "results_bucket_arn": (
        [BUCKET, BUCKET.replace("arn:aws:", "arn:aws-us-gov:")],
        ["", "*", QUEUE, "arn:aws:s3:::*", f"{BUCKET}*", f"{BUCKET}/*", f"{BUCKET}/jobs"],
    ),
    "prometheus_workspace_arn": (
        [WORKSPACE, WORKSPACE.replace("arn:aws:", "arn:aws-us-gov:")],
        ["", "*", QUEUE, f"{WORKSPACE}*", "arn:aws:aps:us-east-1:111111111111:workspace/*"],
    ),
    "prometheus_endpoint": (
        [ENDPOINT, "https://prometheus.example.com/"],
        ["", "https://", "https:///", ENDPOINT[:-1], ENDPOINT.replace("https", "http")],
    ),
}


@pytest.mark.parametrize("name", VALUES)
def test_handed_over_variables_accept_only_one_value_of_the_right_kind(name):
    variable = _top_level_block(SERVING, rf'variable\s+"{name}"')
    (pattern,) = re.findall(rf'condition\s*= can\(regex\("\^(.*)\$", var\.{name}\)\)', variable)
    # Undo HCL's escaping. Terraform's ^ and $ match only at the ends of the value.
    pattern = re.compile(pattern.replace("\\\\", "\\"))
    accepted, refused = VALUES[name]
    for value in accepted:
        assert pattern.fullmatch(value), value
        # Two ARNs or URLs in one value, and a trailing newline.
        refused = [*refused, f"{value},{value} ", f"{value}\n"]
    for value in refused:
        assert not pattern.fullmatch(value), repr(value)


@pytest.mark.parametrize("name", ["gpu_max_size", "vllm_max_model_len"])
def test_handed_over_numbers_must_be_whole_and_at_least_1(name):
    variable = _top_level_block(SERVING, rf'variable\s+"{name}"')
    (condition,) = re.findall(r"(?m)^\s*condition\s*= (.*)$", variable)
    assert condition == f"var.{name} >= 1 && floor(var.{name}) == var.{name}"


def test_the_handoff_file_is_git_ignored():
    # It holds account-specific ARNs: upstream.auto.tfvars.json in each receiving root.
    patterns = (REPO / ".gitignore").read_text().splitlines()
    assert "*.tfvars.json" in patterns
    assert not [pattern for pattern in patterns if re.match(r"!.*tfvars\.json", pattern)]


# ---------------------------------------------------------------------------
# The stage README's "Deploying to AWS" section
# ---------------------------------------------------------------------------


def _layers() -> list[str]:
    return tomllib.loads((TERRAFORM / "layers.toml").read_text())["workstreams"]["01"]


def _deploy_section() -> str:
    readme = (REPO / "01-inference-serving" / "README.md").read_text()
    sections = re.split(r"(?m)^## ", readme)
    assert sections[-1].startswith("Deploying to AWS\n"), "it must be the last ## section"
    return sections[-1]


def _commands(heading: str) -> list[str]:
    """The make commands in the bash blocks under one ### heading, in order."""
    (part,) = re.findall(rf"(?ms)^### {heading}\n(.*?)(?=^### |\Z)", _deploy_section())
    blocks = re.findall(r"(?ms)^```bash\n(.*?)^```$", part)
    return [line for block in blocks for line in block.splitlines() if line.startswith("make ")]


def _plan_and_apply(root: str) -> list[str]:
    return [f"make tf-plan {root}", f"make tf-apply {root}"]


def test_readme_table_lists_base_then_every_layer_in_apply_order():
    rows = re.findall(r"(?m)^\| `([\w-]+)` \| `(deploy/terraform/[\w-]+)` \|", _deploy_section())
    stage = [(layer, f"deploy/terraform/01-{layer}") for layer in _layers()]
    assert rows == [("base", "deploy/terraform/base"), *stage]
    assert all((REPO / root).is_dir() for _, root in rows)


def test_readme_applies_base_and_the_image_then_every_layer_in_order():
    stage = [line for layer in _layers() for line in _plan_and_apply(f"WS=01 LAYER={layer}")]
    assert _commands("Applying") == [*_plan_and_apply("WS=base"), "make push WS=01", *stage]


def test_readme_releases_only_the_last_layer():
    last = f"WS=01 LAYER={_layers()[-1]}"
    assert _commands("Releasing the services") == ["make push WS=01", *_plan_and_apply(last)]


def test_readme_destroys_in_reverse_and_empties_the_bucket_before_its_layer():
    stage = [f"make tf-destroy WS=01 LAYER={layer}" for layer in reversed(_layers())]
    assert _commands("Teardown") == [*stage, "make tf-destroy WS=base"]
    section = _deploy_section()
    emptied = section.index('aws s3 rm "s3://$bucket" --recursive')
    assert section.index("make tf-destroy WS=01 LAYER=platform") < emptied
    assert emptied < section.index("make tf-destroy WS=01 LAYER=data")
    (root, output) = re.findall(r"-chdir=(\S+) output -raw (\w+)", section)[0]
    assert output in _names(REPO / root, "output")


def test_readme_names_only_make_targets_that_exist():
    targets = set(re.findall(r"(?m)^([a-z][a-z0-9-]*):", (REPO / "Makefile").read_text()))
    named = set(re.findall(r"\bmake ([a-z][a-z0-9-]*)", _deploy_section()))
    assert {"push", "tf-plan", "tf-apply", "tf-destroy"} <= named <= targets


def test_readme_and_the_examples_name_the_same_image_repositories():
    (value,) = re.findall(r"(?m)^ecr_repositories\s*= \[(.*)\]$", _deploy_section())
    serving, vllm = re.findall(r'"([^"]+)"', value)
    assert f"$(PUSH_REGISTRY)/{serving}:" in (REPO / "Makefile").read_text()
    for root, prefix, name in ((SERVING, "", serving), (PLATFORM, "vllm_", vllm)):
        example = (root / "terraform.tfvars.example").read_text()
        for setting, before in (("url", "[^/]+/"), ("arn", "[^/]+:repository/")):
            line = rf'(?m)^{prefix}ecr_repository_{setting}\s*= "{before}{name}"$'
            assert re.search(line, example), (root.name, setting)

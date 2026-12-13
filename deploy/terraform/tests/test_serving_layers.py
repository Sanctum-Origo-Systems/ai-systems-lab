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
SERVING = TERRAFORM / "01-serving"
HANDED_OVER = {
    "aws_region",
    "jobs_queue_arn",
    "results_bucket_arn",
    "prometheus_workspace_arn",
    "prometheus_endpoint",
}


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
    # Apply order: 01-serving takes its variables from 01-data's outputs.
    assert layers["workstreams"] == {"01": ["data", "serving"]}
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


# ---------------------------------------------------------------------------
# The handoff
# ---------------------------------------------------------------------------


def test_no_root_reads_remote_state():
    files = [p for p in TERRAFORM.rglob("*.tf") if ".terraform" not in p.parts]
    assert {DATA / "main.tf", SERVING / "main.tf", TERRAFORM / "base" / "main.tf"} <= set(files)
    readers = [p for p in files if "terraform_remote_state" in _strip_comments(p.read_text())]
    assert readers == []


def test_exactly_the_expected_names_pass_from_data_to_serving():
    assert set(_names(DATA, "output")) & set(_names(SERVING, "variable")) == HANDED_OVER
    # An output in both roots would make the name ambiguous for a later layer.
    assert set(_names(DATA, "output")) & set(_names(SERVING, "output")) == set()


@pytest.mark.parametrize("name", sorted(HANDED_OVER))
def test_handed_over_names_are_not_in_the_serving_example(name):
    # Commented-out settings count too: the example must not suggest setting them.
    example = (SERVING / "terraform.tfvars.example").read_text()
    assert not re.search(rf"(?m)^\s*#?\s*{name}\s*=", example)


@pytest.mark.parametrize("name", sorted(HANDED_OVER - {"aws_region"}))
def test_handed_over_variables_are_required_and_name_their_source(name):
    variable = _top_level_block(SERVING, rf'variable\s+"{name}"')
    assert re.search(r"(?m)^  type\s*=\s*string$", variable)
    assert not re.search(r"(?m)^\s*default\s*=", variable)
    (description,) = re.findall(r'(?m)^  description\s*=\s*"(.*)"$', variable)
    assert "01-data" in description


# Fictitious values: what each variable must accept, then what it must refuse.
QUEUE = "arn:aws:sqs:us-east-1:111111111111:ai-systems-lab-01-jobs"
BUCKET = "arn:aws:s3:::ai-systems-lab-01-results-example"
WORKSPACE = "arn:aws:aps:us-east-1:111111111111:workspace/ws-01234567-89ab-cdef"
ENDPOINT = "https://aps-workspaces.us-east-1.amazonaws.com/workspaces/ws-example/"
VALUES = {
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


def test_the_handoff_file_is_git_ignored():
    # It holds account-specific ARNs: upstream.auto.tfvars.json in each receiving root.
    patterns = (REPO / ".gitignore").read_text().splitlines()
    assert "*.tfvars.json" in patterns
    assert not [pattern for pattern in patterns if re.match(r"!.*tfvars\.json", pattern)]

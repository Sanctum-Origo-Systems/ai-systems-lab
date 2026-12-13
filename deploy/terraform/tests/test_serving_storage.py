"""Offline guards on stage 01's storage: no terraform binary, AWS or network needed.

The results bucket is in 01-data/storage.tf, the service log groups in 01-serving/storage.tf.
"""

import re
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
DATA = TERRAFORM / "01-data" / "storage.tf"
DATA_OUTPUTS = TERRAFORM / "01-data" / "outputs.tf"
LOGS = TERRAFORM / "01-serving" / "storage.tf"
EACH_FILE = pytest.mark.parametrize("path", [DATA, LOGS], ids=lambda path: path.parent.name)
SERVICES = ("admission", "worker", "autoscaler")
BLOCK_PUBLIC_ACCESS = (
    "block_public_acls",
    "block_public_policy",
    "ignore_public_acls",
    "restrict_public_buckets",
)


def _strip_comments(text: str) -> str:
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _source(path: Path) -> str:
    assert path.is_file(), f"missing {path}"
    return _strip_comments(path.read_text())


def _block_bodies(source: str, header: str) -> list[str]:
    """Return the body of every block whose header matches the regex `header`."""
    bodies = []
    for match in re.finditer(header + r"\s*\{", source):
        depth, start = 1, match.end()
        i = start
        while depth:
            assert i < len(source), f"unbalanced braces in block {header!r}"
            if source[i] == "{":
                depth += 1
            elif source[i] == "}":
                depth -= 1
            i += 1
        bodies.append(source[start : i - 1])
    return bodies


def _block_body(source: str, header: str) -> str:
    """Return the body of the single block whose header matches the regex `header`."""
    bodies = _block_bodies(source, header)
    assert len(bodies) == 1, f"expected exactly one block matching {header!r}, got {len(bodies)}"
    return bodies[0]


def _resource(resource_type: str) -> str:
    """Body of one of the results bucket's resources, all named `results`."""
    return _block_body(_source(DATA), rf'resource\s+"{resource_type}"\s+"results"')


def _log_groups() -> str:
    return _block_body(_source(LOGS), r'resource\s+"aws_cloudwatch_log_group"\s+"service"')


def _output(path: Path, name: str) -> str:
    return _block_body(_source(path), rf'output\s+"{name}"')


def _attr(body: str, key: str) -> str:
    """The right-hand side of `key = value` on one line of body (quoted keys allowed)."""
    match = re.search(rf'^\s*"?{re.escape(key)}"?\s*=\s*(.+?)\s*$', body, re.MULTILINE)
    assert match, f"no {key} attribute"
    return match.group(1)


def _list_items(body: str, key: str) -> list[str]:
    """The comma-separated items of a multi-line `key = [ ... ]` in body."""
    match = re.search(rf"^\s*{re.escape(key)}\s*=\s*\[(.*?)\]", body, re.MULTILINE | re.DOTALL)
    assert match, f"no {key} list"
    return [item.strip() for item in match.group(1).split(",") if item.strip()]


@pytest.mark.parametrize("setting", BLOCK_PUBLIC_ACCESS)
def test_public_access_block_setting_is_true(setting):
    assert _attr(_resource("aws_s3_bucket_public_access_block"), setting) == "true"


def test_public_access_block_targets_results_bucket():
    body = _resource("aws_s3_bucket_public_access_block")
    assert _attr(body, "bucket") == "aws_s3_bucket.results.id"


def test_object_ownership_is_bucket_owner_enforced():
    body = _resource("aws_s3_bucket_ownership_controls")
    assert _attr(body, "bucket") == "aws_s3_bucket.results.id"
    assert _attr(_block_body(body, r"rule"), "object_ownership") == '"BucketOwnerEnforced"'


def test_default_encryption_is_sse_s3():
    body = _resource("aws_s3_bucket_server_side_encryption_configuration")
    assert _attr(body, "bucket") == "aws_s3_bucket.results.id"
    default = _block_body(body, r"apply_server_side_encryption_by_default")
    assert _attr(default, "sse_algorithm") == '"AES256"'


def test_bucket_policy_denies_insecure_transport_on_bucket_and_objects():
    policy = _resource("aws_s3_bucket_policy")
    assert _attr(policy, "bucket") == "aws_s3_bucket.results.id"
    assert not re.search(r'"Allow"', policy), "bucket policy must grant nothing"
    statement = _block_body(policy, r"Statement\s*=\s*\[\s*")
    assert _attr(statement, "Effect") == '"Deny"'
    assert _attr(statement, "Principal") == '"*"'
    assert _attr(statement, "Action") == '"s3:*"'
    assert _list_items(statement, "Resource") == [
        "aws_s3_bucket.results.arn",
        '"${aws_s3_bucket.results.arn}/*"',
    ]
    secure = _block_body(_block_body(statement, r"Condition\s*="), r"Bool\s*=")
    assert _attr(secure, "aws:SecureTransport") == '"false"'


def test_lifecycle_expires_only_jobs_prefix_after_seven_days():
    body = _resource("aws_s3_bucket_lifecycle_configuration")
    assert _attr(body, "bucket") == "aws_s3_bucket.results.id"
    rules = _block_bodies(body, r"(?m)^\s*rule")
    expiring = [rule for rule in rules if re.search(r"(?m)^\s*expiration\s*\{", rule)]
    # Only one rule expires objects, so nothing outside jobs/ is expired.
    assert len(expiring) == 1, "exactly one lifecycle rule may expire objects"
    (rule,) = expiring
    assert _attr(rule, "status") == '"Enabled"'
    assert _attr(_block_body(rule, r"filter"), "prefix") == '"jobs/"'
    assert _attr(_block_body(rule, r"expiration"), "days") == "7"


def test_log_groups_exist_for_each_service():
    body = _log_groups()
    services = re.findall(r'"([^"]*)"', _attr(body, "for_each"))
    assert sorted(services) == sorted(SERVICES)
    assert "each.key" in _attr(body, "name")


def test_log_groups_keep_seven_days():
    headers = re.findall(r'resource\s+"aws_cloudwatch_log_group"', _source(LOGS) + _source(DATA))
    assert len(headers) == 1, "all service log groups come from the one for_each resource"
    assert _attr(_log_groups(), "retention_in_days") == "7"


def test_bucket_outputs_are_its_name_and_arn():
    name = _output(DATA_OUTPUTS, "results_bucket_name")
    assert _attr(name, "value") == "aws_s3_bucket.results.id"
    arn = _output(DATA_OUTPUTS, "results_bucket_arn")
    assert _attr(arn, "value") == "aws_s3_bucket.results.arn"


def test_log_group_names_output_covers_every_service():
    value = _attr(_output(LOGS, "log_group_names"), "value")
    # Keyed by service over the for_each resource, so every service in for_each is covered.
    assert re.fullmatch(
        r"\{\s*for\s+(\w+)\s*,\s*(\w+)\s+in\s+aws_cloudwatch_log_group\.service\s*:"
        r"\s*\1\s*=>\s*\2\.name\s*\}",
        value,
    ), value


SKIP = re.compile(r"#\s*checkov:skip=(?P<id>[^:\s]*):?(?P<reason>.*)$")


@EACH_FILE
def test_every_checkov_skip_has_id_and_reason(path):
    skips = [m for line in path.read_text().splitlines() if (m := SKIP.search(line))]
    for skip in skips:
        assert re.fullmatch(r"CKV2?_AWS_\d+", skip["id"]), skip.group(0)
        assert skip["reason"].strip(), skip.group(0)


@EACH_FILE
@pytest.mark.parametrize(
    "check",
    [
        "CKV_AWS_19",  # SSE default encryption
        "CKV_AWS_53",
        "CKV_AWS_54",
        "CKV_AWS_55",
        "CKV_AWS_56",  # Block Public Access
        "CKV2_AWS_6",  # public access block attached
        "CKV2_AWS_61",  # lifecycle configuration
        "CKV_AWS_300",  # lifecycle aborts incomplete uploads
    ],
)
def test_required_controls_are_never_skipped(check, path):
    assert not re.search(rf"checkov:skip={check}:", path.read_text())


@EACH_FILE
def test_no_open_cidr(path):
    # Raw text, comments included.
    assert "0.0.0.0/0" not in path.read_text()

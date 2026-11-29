"""Offline guards on the ttl-alert module's .tf source: no terraform binary needed."""

import re
from pathlib import Path

MODULE = Path(__file__).resolve().parent.parent
EXPECTED_FILES = ("main.tf", "variables.tf", "outputs.tf", "versions.tf")


def _strip_comments(text: str) -> str:
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _tf_sources() -> dict[str, str]:
    files = sorted(MODULE.rglob("*.tf"))
    assert files, f"no .tf files under {MODULE}"
    return {str(p.relative_to(MODULE)): _strip_comments(p.read_text()) for p in files}


def _all_source() -> str:
    return "\n".join(_tf_sources().values())


def _resource_bodies(resource_type: str) -> list[str]:
    """Return the body of every `resource "<type>" "<name>" { ... }` block."""
    source = _all_source()
    bodies = []
    for match in re.finditer(rf'resource\s+"{re.escape(resource_type)}"\s+"[^"]+"\s*\{{', source):
        depth, start = 1, match.end()
        i = start
        while depth:
            assert i < len(source), f"unbalanced braces in {resource_type} block"
            if source[i] == "{":
                depth += 1
            elif source[i] == "}":
                depth -= 1
            i += 1
        bodies.append(source[start : i - 1])
    return bodies


def test_module_files_exist():
    for name in EXPECTED_FILES:
        assert (MODULE / name).is_file(), f"missing {name}"


def test_no_managed_policy_attachment_resources():
    for path, text in _tf_sources().items():
        assert not re.search(r'resource\s+"aws_iam_role_policy_attachment"', text), path
        assert not re.search(r'resource\s+"aws_iam_policy_attachment"', text), path


def test_no_managed_policy_arns():
    for path, text in _tf_sources().items():
        assert not re.search(r"\bmanaged_policy_arns\b", text), path


def test_exclusive_attachments_with_empty_policy_arns():
    bodies = _resource_bodies("aws_iam_role_policy_attachments_exclusive")
    assert len(bodies) == 1, "expected exactly one aws_iam_role_policy_attachments_exclusive"
    assert re.search(r"^\s*policy_arns\s*=\s*\[\s*\]\s*$", bodies[0], re.MULTILINE)


def test_log_group_retention_is_seven_days():
    bodies = _resource_bodies("aws_cloudwatch_log_group")
    assert len(bodies) == 1, "expected exactly one aws_cloudwatch_log_group"
    assert re.search(r"^\s*retention_in_days\s*=\s*7\s*$", bodies[0], re.MULTILINE)


def test_log_group_is_named_for_the_function():
    (body,) = _resource_bodies("aws_cloudwatch_log_group")
    assert re.search(r'^\s*name\s*=\s*"/aws/lambda/\$\{var\.function_name\}"', body, re.MULTILINE)


DESTRUCTIVE = re.compile(r"(?i)(delete|terminate|stop|modify|put.*policy|\*)")


def _policy_actions() -> list[str]:
    """Every string in an `Action = "..."` or `Action = [ ... ]` of the role policy."""
    body = "\n".join(_resource_bodies("aws_iam_role_policy"))
    actions = []
    for value in re.findall(r'\bAction\s*=\s*(\[[^\]]*\]|"[^"]*")', body):
        actions.extend(re.findall(r'"([^"]*)"', value))
    return actions


def test_policy_has_no_wildcard_or_destructive_action():
    actions = _policy_actions()
    flagged = [a for a in actions if a != "logs:PutLogEvents" and DESTRUCTIVE.search(a)]
    assert not flagged, flagged
    assert sorted(set(actions)) == [
        "logs:CreateLogStream",
        "logs:PutLogEvents",
        "sns:Publish",
        "tag:GetResources",
    ]

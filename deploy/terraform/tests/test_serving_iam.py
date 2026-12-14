"""Offline guards on stage 01's IAM: no terraform binary, AWS or network needed.

The test reads every inline policy statement out of the .tf source, works out which
role it lands on and which inference_backend, admission_exec_enabled or enable_tracing
guard it depends on, and checks the resulting grants per role against the spec.

Policies are read from every .tf file in every 01-* root, so a role, policy or wildcard
added to any layer is caught. The GPU role's own grants are checked in test_serving_gpu.py.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
ROOT = TERRAFORM / "01-app"
DATA = TERRAFORM / "01-data"
PLATFORM = TERRAFORM / "01-platform"
IAM = ROOT / "iam.tf"
SERVICES = ("admission", "worker", "autoscaler")
ROLES = ("execution", *SERVICES)
BACKENDS = ("vllm", "bedrock")
OPEN_TO_CLOSE = {"{": "}", "[": "]", "(": ")"}

EXECUTION_ACTIONS = {
    "ecr:GetAuthorizationToken",
    "ecr:BatchGetImage",
    "ecr:GetDownloadUrlForLayer",
    "ecr:BatchCheckLayerAvailability",
    "logs:CreateLogStream",
    "logs:PutLogEvents",
}
JOB_OBJECTS = {"s3:GetObject", "s3:PutObject"}
# Without it, S3 answers 403 instead of 404 for an object that doesn't exist.
LIST_BUCKET = "s3:ListBucket"
BEDROCK = "bedrock:InvokeModelWithResponseStream"
SCALE = "autoscaling:SetDesiredCapacity"
# Session channel actions, for ECS Exec and for Session Manager on the GPU instance. They
# have no resource-level permissions, so AWS accepts only "*".
EXEC_CHANNELS = {
    "ssmmessages:CreateControlChannel",
    "ssmmessages:CreateDataChannel",
    "ssmmessages:OpenControlChannel",
    "ssmmessages:OpenDataChannel",
}
# The collector sidecar's actions, on every task role. X-Ray's has no resource-level
# permissions either, and exists only with enable_tracing.
WRITE_METRICS = "aps:RemoteWrite"
WRITE_TRACES = "xray:PutTraceSegments"
ALWAYS = {
    "execution": EXECUTION_ACTIONS,
    "admission": {"sqs:SendMessage", WRITE_METRICS, LIST_BUCKET} | JOB_OBJECTS,
    "worker": {
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility",
        "sqs:GetQueueAttributes",
        WRITE_METRICS,
        LIST_BUCKET,
    }
    | JOB_OBJECTS,
    "autoscaler": {"sqs:GetQueueAttributes", WRITE_METRICS},
}
EXPECTED = {
    "vllm": {**ALWAYS, "autoscaler": ALWAYS["autoscaler"] | {SCALE}},
    "bedrock": {
        **ALWAYS,
        "admission": ALWAYS["admission"] | {BEDROCK},
        "worker": ALWAYS["worker"] | {BEDROCK},
    },
}
# Every task-role statement grants one service's actions on exactly these resources. The
# queue, bucket and workspace ARNs are 01-data's outputs and the Auto Scaling group's is
# 01-platform's. Both roots' outputs are pinned in test_serving_core.py.
TASK_RESOURCES = {
    "sqs": ["var.jobs_queue_arn"],
    "s3": ["local.job_objects_arn"],
    "bedrock": ["var.bedrock_model_arn"],
    "autoscaling": ["var.gpu_asg_arn"],
    "ssmmessages": ['"*"'],
    "aps": ["var.prometheus_workspace_arn"],
    "xray": ['"*"'],
}
# The one action granted on something other than its service's entry above: the bucket itself.
ACTION_RESOURCES = {LIST_BUCKET: ["var.results_bucket_arn"]}


# ---------------------------------------------------------------------------
# A small reader for the HCL subset the root's IAM resources use.
# ---------------------------------------------------------------------------


def _strip_comments(text: str) -> str:
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _source() -> str:
    assert IAM.is_file(), f"missing {IAM}"
    return _strip_comments(IAM.read_text())


def _root_source() -> str:
    """Every .tf file in every 01-* root."""
    paths = sorted(TERRAFORM.glob("01-*/*.tf"))
    assert {IAM, PLATFORM / "gpu.tf", DATA / "main.tf"} <= set(paths), paths
    return "\n".join(_strip_comments(path.read_text()) for path in paths)


def _scan(text: str):
    """Yield (index, char, bracket depth) for each char outside a quoted string.

    Quotes toggle naively, so `"${x["k"]}"` reads as two strings around `k`; brackets
    and commas inside either part are skipped, which keeps the depth right.
    """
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


def _blocks(source: str, header: str) -> list[tuple[re.Match, str]]:
    """(header match, body) for every block whose header matches the regex `header`."""
    return [(m, _enclosed(source, m.end() - 1)) for m in re.finditer(header + r"\s*\{", source)]


def _block(source: str, header: str) -> str:
    blocks = _blocks(source, header)
    assert len(blocks) == 1, f"expected exactly one block matching {header!r}, got {len(blocks)}"
    return blocks[0][1]


def _split_top_level(text: str, separators: str) -> list[str]:
    """Split text on any of `separators` that sit outside every bracket and string."""
    cuts = [i for i, ch, depth in _scan(text) if depth == 0 and ch in separators]
    bounds = zip([-1, *cuts], [*cuts, len(text)], strict=True)
    parts = [text[start + 1 : end].strip() for start, end in bounds]
    return [part for part in parts if part]


def _entries(body: str) -> dict[str, str]:
    """The top-level `key = value` entries of a block or object body."""
    entries = {}
    for entry in _split_top_level(body, "\n,"):
        match = re.fullmatch(r'"?([\w:.-]+)"?\s*=\s*(.+)', entry, re.DOTALL)
        if match:
            assert match[1] not in entries, f"duplicate key {match[1]}"
            entries[match[1]] = match[2].strip()
    return entries


def _items(value: str) -> list[str]:
    """A `[a, b]` list as its raw items; a single value as a one-item list."""
    if value.startswith("["):
        return _split_top_level(_enclosed(value, 0), ",")
    return [value]


def _literal(value: str) -> str:
    match = re.fullmatch(r'"([^"$]*)"', value)
    assert match, f"expected a plain string literal, got {value}"
    return match[1]


def _statements(body: str) -> list[dict[str, str]]:
    """Each object in the `Statement = [ ... ]` list of a jsonencode'd policy."""
    lists = list(re.finditer(r"Statement\s*=\s*\[", body))
    assert len(lists) == 1, "expected exactly one Statement list"
    return [_entries(_enclosed(obj, 0)) for obj in _items(body[lists[0].end() - 1 :].strip())]


@dataclass(frozen=True)
class Statement:
    policy: str  # name of the aws_iam_role_policy resource
    roles: tuple[str, ...]
    backend: str | None  # the inference_backend the statement exists for, or None if always
    exec_only: bool  # exists only when admission_exec_enabled is true
    tracing_only: bool  # exists only when enable_tracing is true
    entries: dict

    @property
    def actions(self) -> list[str]:
        return [_literal(a) for a in _items(self.entries["Action"])]

    @property
    def resources(self) -> list[str]:
        return _items(self.entries["Resource"])


EXEC_GUARD = re.compile(r"var\.admission_exec_enabled\s*\?\s*1\s*:\s*0")
# toset([...]), alone or behind an inference_backend or enable_tracing condition.
FOR_EACH = re.compile(
    r'(?P<guard>(?:var\.inference_backend\s*==\s*"(?P<backend>\w+)"|(?P<tracing>var\.enable_tracing))\s*\?\s*)?'
    r"toset\((?P<keys>\[[^\]]*\])\)(?(guard)\s*:\s*toset\(\[\s*\]\))"
)


def _guard(entries: dict[str, str]) -> tuple[str | None, list[str] | None, bool, bool]:
    """(backend, for_each keys, exec_only, tracing_only) of a policy's count or for_each."""
    if "count" in entries:
        if EXEC_GUARD.fullmatch(entries["count"]):
            return None, None, True, False
        match = re.fullmatch(
            r'var\.inference_backend\s*==\s*"(\w+)"\s*\?\s*1\s*:\s*0', entries["count"]
        )
        assert match, f"unrecognised count guard: {entries['count']}"
        return match[1], None, False, False
    if "for_each" in entries:
        match = FOR_EACH.fullmatch(entries["for_each"])
        assert match, f"unrecognised for_each guard: {entries['for_each']}"
        keys = [_literal(key) for key in _items(match["keys"])]
        return match["backend"], keys, False, match["tracing"] is not None
    return None, None, False, False


def _roles(role: str, keys: list[str] | None) -> tuple[str, ...]:
    if role == "aws_iam_role.execution.id":
        return ("execution",)
    if role == "aws_iam_role.gpu.id":
        return ("gpu",)
    if match := re.fullmatch(r'aws_iam_role\.task\["(\w+)"\]\.id', role):
        return (match[1],)
    assert role == "aws_iam_role.task[each.key].id" and keys, f"unrecognised role: {role}"
    return tuple(keys)


def _policy_statements(source: str) -> list[Statement]:
    statements = []
    for header, body in _blocks(source, r'resource\s+"aws_iam_role_policy"\s+"(\w+)"'):
        entries = _entries(body)
        backend, keys, exec_only, tracing_only = _guard(entries)
        roles = _roles(entries["role"], keys)
        for statement in _statements(body):
            statements.append(
                Statement(header[1], roles, backend, exec_only, tracing_only, statement)
            )
    return statements


def _ecs_statements() -> list[Statement]:
    """Every statement in any 01-* root on the execution role or a task role."""
    return [s for s in _policy_statements(_root_source()) if s.roles != ("gpu",)]


def _grants(backend: str, exec_enabled: bool = False, tracing: bool = False) -> dict[str, set[str]]:
    grants = {role: set() for role in ROLES}
    for s in _ecs_statements():
        switched_off = (s.exec_only and not exec_enabled) or (s.tracing_only and not tracing)
        if s.backend in (None, backend) and not switched_off:
            for role in s.roles:
                grants[role] |= set(s.actions)
    return grants


def _is_ecr_token(s: Statement) -> bool:
    return s.roles == ("execution",) and s.actions == ["ecr:GetAuthorizationToken"]


def _is_exec_channels(s: Statement) -> bool:
    """The admission-only ECS Exec grant, guarded by admission_exec_enabled."""
    exact = len(s.actions) == len(EXEC_CHANNELS) and set(s.actions) == EXEC_CHANNELS
    return s.roles == ("admission",) and s.exec_only and s.backend is None and exact


def _is_gpu_ecr_token(s: Statement) -> bool:
    return s.roles == ("gpu",) and s.actions == ["ecr:GetAuthorizationToken"]


def _is_gpu_session(s: Statement) -> bool:
    """The GPU role's Session Manager grant: exactly the four channel actions."""
    return s.roles == ("gpu",) and sorted(s.actions) == sorted(EXEC_CHANNELS)


def _is_write_traces(s: Statement) -> bool:
    """The sidecar's X-Ray grant on the three task roles, guarded by enable_tracing."""
    guarded = s.tracing_only and not s.exec_only and s.backend is None
    named = s.policy == "write_traces" and s.roles == SERVICES
    return named and guarded and s.actions == [WRITE_TRACES]


STAR_ALLOWED = (
    _is_ecr_token,
    _is_exec_channels,
    _is_gpu_ecr_token,
    _is_gpu_session,
    _is_write_traces,
)


def _wildcards(source: str) -> list[str]:
    """Every wildcard action, and every bare "*" resource outside the five allowed statements.

    Only the ECR token statements on the execution and gpu roles, the ECS Exec channel
    statement on the admission task role, the Session Manager channel statement on the gpu
    role and the write_traces statement on the task roles may use a bare "*" resource: none
    has resource-level permissions.
    """
    found = []
    for s in _policy_statements(source):
        found += [f"{s.policy}: action {a}" for a in s.actions if "*" in a]
        if not any(allowed(s) for allowed in STAR_ALLOWED):
            found += [f"{s.policy}: resource {r}" for r in s.resources if r == '"*"']
    return found


# ---------------------------------------------------------------------------
# Wildcards
# ---------------------------------------------------------------------------


def test_no_wildcard_action_or_resource():
    assert _policy_statements(_source()), "iam.tf defines no policy statements"
    assert _wildcards(_root_source()) == []


def test_wildcard_scan_catches_star_actions_and_resources():
    source = """
    resource "aws_iam_role_policy" "bad" {
      role = aws_iam_role.task["worker"].id
      policy = jsonencode({
        Statement = [
          { Effect = "Allow", Action = ["s3:*"], Resource = ["arn:aws:s3:::x/jobs/*"] },
          { Effect = "Allow", Action = "sqs:SendMessage", Resource = "*" },
        ]
      })
    }
    resource "aws_iam_role_policy" "ok" {
      role = aws_iam_role.execution.id
      policy = jsonencode({
        Statement = [
          { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = ["*"] },
        ]
      })
    }
    """
    assert _wildcards(source) == ["bad: action s3:*", 'bad: resource "*"']


def test_only_bare_star_resources_are_the_five_named_statements():
    starred = [s for s in _policy_statements(_root_source()) if '"*"' in s.resources]
    assert all(s.resources == ['"*"'] for s in starred)
    found = [(s.policy, s.roles, s.backend, s.exec_only, sorted(s.actions)) for s in starred]
    assert sorted(found, key=lambda f: (f[0], f[4])) == [
        ("admission_exec", ("admission",), None, True, sorted(EXEC_CHANNELS)),
        ("execution", ("execution",), None, False, ["ecr:GetAuthorizationToken"]),
        ("gpu", ("gpu",), None, False, ["ecr:GetAuthorizationToken"]),
        ("gpu", ("gpu",), None, False, sorted(EXEC_CHANNELS)),
        ("write_traces", SERVICES, None, False, [WRITE_TRACES]),
    ]
    assert [s.policy for s in starred if s.tracing_only] == ["write_traces"]


def _exec_grant(role: str = "admission", extra_action: str = "", guarded: bool = True) -> str:
    """An ECS Exec grant resource, optionally on another role, widened or unguarded."""
    names = sorted(EXEC_CHANNELS) + ([extra_action] if extra_action else [])
    actions = ", ".join(f'"{a}"' for a in names)
    count = "count = var.admission_exec_enabled ? 1 : 0" if guarded else ""
    return f"""
    resource "aws_iam_role_policy" "exec" {{
      {count}
      role = aws_iam_role.task["{role}"].id
      policy = jsonencode({{
        Statement = [
          {{ Effect = "Allow", Action = [{actions}], Resource = ["*"] }},
        ]
      }})
    }}
    """


def test_wildcard_scan_allows_the_exec_grant_only_as_specified():
    assert _wildcards(_exec_grant()) == []
    flagged = ['exec: resource "*"']
    assert _wildcards(_exec_grant(role="worker")) == flagged
    assert _wildcards(_exec_grant(role="autoscaler")) == flagged
    assert _wildcards(_exec_grant(extra_action="ssm:StartSession")) == flagged
    assert _wildcards(_exec_grant(guarded=False)) == flagged


def _star_grant(role: str, actions: set[str]) -> str:
    """One statement granting `actions` on a bare "*" resource to the role `role` refers to."""
    names = ", ".join(f'"{a}"' for a in sorted(actions))
    return f"""
    resource "aws_iam_role_policy" "star" {{
      role = {role}
      policy = jsonencode({{
        Statement = [
          {{ Effect = "Allow", Action = [{names}], Resource = ["*"] }},
        ]
      }})
    }}
    """


def test_wildcard_scan_allows_the_gpu_grants_only_as_specified():
    gpu, execution = "aws_iam_role.gpu.id", "aws_iam_role.execution.id"
    token = {"ecr:GetAuthorizationToken"}
    assert _wildcards(_star_grant(gpu, token)) == []
    assert _wildcards(_star_grant(gpu, EXEC_CHANNELS)) == []
    flagged = ['star: resource "*"']
    assert _wildcards(_star_grant(execution, EXEC_CHANNELS)) == flagged
    for extra in ("ssm:GetParameter", "ssm:UpdateInstanceInformation", *token):
        assert _wildcards(_star_grant(gpu, EXEC_CHANNELS | {extra})) == flagged
    assert _wildcards(_star_grant(gpu, EXEC_CHANNELS - {"ssmmessages:OpenDataChannel"})) == flagged
    assert _wildcards(_star_grant(gpu, token | {"ecr:BatchGetImage"})) == flagged


def _traces_grant(
    name: str = "write_traces",
    actions: tuple[str, ...] = (WRITE_TRACES,),
    for_each: str = 'var.enable_tracing ? toset(["admission", "worker", "autoscaler"]) : toset([])',
) -> str:
    """The X-Ray grant, optionally renamed, widened or with another for_each."""
    names = ", ".join(f'"{a}"' for a in actions)
    return f"""
    resource "aws_iam_role_policy" "{name}" {{
      for_each = {for_each}
      role     = aws_iam_role.task[each.key].id
      policy = jsonencode({{
        Statement = [
          {{ Effect = "Allow", Action = [{names}], Resource = ["*"] }},
        ]
      }})
    }}
    """


def test_wildcard_scan_allows_the_traces_grant_only_as_specified():
    assert _wildcards(_traces_grant()) == []
    flagged = ['write_traces: resource "*"']
    assert _wildcards(_traces_grant(name="other")) == ['other: resource "*"']
    assert _wildcards(_traces_grant(actions=(WRITE_TRACES, "xray:GetTraceSummaries"))) == flagged
    unguarded = 'toset(["admission", "worker", "autoscaler"])'
    assert _wildcards(_traces_grant(for_each=unguarded)) == flagged
    by_backend = f'var.inference_backend == "vllm" ? {unguarded} : toset([])'
    assert _wildcards(_traces_grant(for_each=by_backend)) == flagged


def test_exec_grant_is_one_count_guarded_policy_on_the_admission_task_role():
    header = r'resource\s+"aws_iam_role_policy"\s+"admission_exec"'
    entries = _entries(_block(_source(), header))
    assert EXEC_GUARD.fullmatch(entries["count"]), entries["count"]
    assert entries["role"] == 'aws_iam_role.task["admission"].id'
    exec_statements = [s for s in _ecs_statements() if s.exec_only]
    assert [s.policy for s in exec_statements] == ["admission_exec"]
    assert all(_is_exec_channels(s) for s in exec_statements)


def test_every_statement_allows_with_plain_action_and_resource():
    root = _root_source()
    for s in _policy_statements(root):
        assert _literal(s.entries["Effect"]) == "Allow", s.policy
        assert s.actions and s.resources, s.policy
    # NotAction and NotResource grant everything except a list, which is a wildcard in disguise.
    assert "NotAction" not in root
    assert "NotResource" not in root


# ---------------------------------------------------------------------------
# Roles and their grants
# ---------------------------------------------------------------------------


def _names(source: str, resource_type: str) -> list[str]:
    return sorted(re.findall(rf'resource\s+"{resource_type}"\s+"([^"]+)"', source))


def test_iam_surface_is_only_roles_inline_policies_and_the_gpu_profile():
    # No managed policies or attachments, so the inline policies are every grant there is.
    root = _root_source()
    types = set(re.findall(r'(?:resource|data)\s+"(aws_iam_\w+)"', root))
    assert types == {"aws_iam_role", "aws_iam_role_policy", "aws_iam_instance_profile"}
    # These two settings of aws_iam_role grant without a resource of their own.
    assert "managed_policy_arns" not in root
    assert "inline_policy" not in root
    assert _names(root, "aws_iam_role") == ["execution", "gpu", "task"]
    assert _names(root, "aws_iam_instance_profile") == ["gpu"]
    # Only the gpu policy and the collector sidecar's two policies are outside iam.tf.
    ecs_policies = [
        "admission",
        "admission_exec",
        "autoscaler",
        "autoscaler_scaling",
        "bedrock",
        "execution",
        "worker",
    ]
    assert _names(_source(), "aws_iam_role_policy") == ecs_policies
    sidecar_policies = ["write_metrics", "write_traces"]
    assert _names(root, "aws_iam_role_policy") == sorted([*ecs_policies, "gpu", *sidecar_policies])
    (gpu_roles,) = {s.roles for s in _policy_statements(root) if s.policy == "gpu"}
    assert gpu_roles == ("gpu",)
    task = _entries(_block(_source(), r'resource\s+"aws_iam_role"\s+"task"'))
    assert sorted(re.findall(r'"(\w+)"', task["for_each"])) == sorted(SERVICES)


@pytest.mark.parametrize("backend", BACKENDS)
def test_each_role_has_exactly_the_spec_actions(backend):
    assert _grants(backend) == EXPECTED[backend]


@pytest.mark.parametrize("backend", BACKENDS)
def test_exec_adds_only_the_channel_actions_to_admission(backend):
    expected = {**EXPECTED[backend], "admission": EXPECTED[backend]["admission"] | EXEC_CHANNELS}
    assert _grants(backend, exec_enabled=True) == expected


@pytest.mark.parametrize("backend", BACKENDS)
def test_tracing_adds_only_the_xray_write_action_to_the_task_roles(backend):
    expected = {role: set(actions) for role, actions in EXPECTED[backend].items()}
    for service in SERVICES:
        expected[service].add(WRITE_TRACES)
    assert _grants(backend, tracing=True) == expected


@pytest.mark.parametrize("exec_enabled", [False, True])
@pytest.mark.parametrize("backend", BACKENDS)
def test_no_task_role_has_ecr_or_logs_actions(backend, exec_enabled):
    for service in SERVICES:
        grants = _grants(backend, exec_enabled, tracing=True)[service]
        leaked = [a for a in grants if a.startswith(("ecr:", "logs:"))]
        assert leaked == [], service


def test_execution_role_pulls_one_repository_and_writes_three_log_groups():
    statements = [s for s in _ecs_statements() if "execution" in s.roles]
    by_resource = {tuple(s.resources): set(s.actions) for s in statements}
    log_streams = tuple(
        f'"${{aws_cloudwatch_log_group.service["{service}"].arn}}:*"' for service in SERVICES
    )
    assert by_resource == {
        ('"*"',): {"ecr:GetAuthorizationToken"},
        ("var.ecr_repository_arn",): {
            "ecr:BatchGetImage",
            "ecr:GetDownloadUrlForLayer",
            "ecr:BatchCheckLayerAvailability",
        },
        log_streams: {"logs:CreateLogStream", "logs:PutLogEvents"},
    }


def _misscoped(statements: list[Statement]) -> list[str]:
    """Every action a task-role statement grants on anything but that action's own resources."""
    return [
        f"{s.policy}: {action} on {', '.join(s.resources)}"
        for s in statements
        if s.roles != ("execution",)
        for action in s.actions
        if s.resources != ACTION_RESOURCES.get(action, TASK_RESOURCES[action.split(":")[0]])
    ]


def test_task_statements_are_scoped_to_their_own_resources():
    for s in _ecs_statements():
        if s.roles != ("execution",):
            services = {a.split(":")[0] for a in s.actions}
            assert len(services) == 1, f"{s.policy}: one AWS service per statement"
    assert _misscoped(_ecs_statements()) == []


def _s3_grant(actions: list[str], resource: str) -> list[Statement]:
    """One statement granting `actions` on `resource` to the worker's task role."""
    names = ", ".join(f'"{a}"' for a in actions)
    return _policy_statements(f"""
    resource "aws_iam_role_policy" "s3" {{
      role = aws_iam_role.task["worker"].id
      policy = jsonencode({{
        Statement = [
          {{ Effect = "Allow", Action = [{names}], Resource = [{resource}] }},
        ]
      }})
    }}
    """)


def test_scope_check_accepts_the_bucket_itself_for_list_bucket_only():
    bucket, objects = "var.results_bucket_arn", "local.job_objects_arn"
    assert _misscoped(_s3_grant([LIST_BUCKET], bucket)) == []
    assert _misscoped(_s3_grant(sorted(JOB_OBJECTS), objects)) == []
    for action in sorted(JOB_OBJECTS):
        flagged = [f"s3: {action} on {bucket}"]
        assert _misscoped(_s3_grant([action], bucket)) == flagged
        assert _misscoped(_s3_grant([LIST_BUCKET, action], bucket)) == flagged
    assert _misscoped(_s3_grant([LIST_BUCKET], objects)) == [f"s3: {LIST_BUCKET} on {objects}"]
    both = f"{bucket}, {objects}"
    assert _misscoped(_s3_grant([LIST_BUCKET], both)) == [f"s3: {LIST_BUCKET} on {both}"]


def test_only_admission_and_worker_list_the_results_bucket_with_no_condition():
    listing = [s for s in _policy_statements(_root_source()) if LIST_BUCKET in s.actions]
    assert [(s.policy, s.roles) for s in listing] == [
        ("admission", ("admission",)),
        ("worker", ("worker",)),
    ]
    for s in listing:
        # The whole statement. A GetObject request carries no s3:prefix key, so a Condition on
        # it would never match and a missing object would be a 403 again.
        assert s.entries == {
            "Sid": '"ListResultsBucket"',
            "Effect": '"Allow"',
            "Action": '["s3:ListBucket"]',
            "Resource": "[var.results_bucket_arn]",
        }, s.policy


def test_job_objects_are_the_jobs_prefix_of_the_results_bucket():
    local = _entries(_block(_source(), r"locals"))
    assert local["job_objects_arn"] == '"${var.results_bucket_arn}/jobs/*"'


# ---------------------------------------------------------------------------
# Backend guards
# ---------------------------------------------------------------------------


def test_auto_scaling_is_granted_only_to_autoscaler_when_backend_is_vllm():
    scaling = [s for s in _policy_statements(_source()) if SCALE in s.actions]
    assert scaling, "no Auto Scaling statement"
    for s in scaling:
        assert s.backend == "vllm", s.policy
        assert s.roles == ("autoscaler",), s.policy


def test_bedrock_is_granted_only_to_admission_and_worker_when_backend_is_bedrock():
    statements = _policy_statements(_source())
    invoking = [s for s in statements if any(a.startswith("bedrock:") for a in s.actions)]
    assert invoking, "no Bedrock statement"
    for s in invoking:
        assert s.backend == "bedrock", s.policy
        assert s.actions == [BEDROCK], s.policy
    roles = {role for s in invoking for role in s.roles}
    assert roles == {"admission", "worker"}


def test_only_backend_specific_statements_are_guarded():
    for s in _ecs_statements():
        backend_specific = {SCALE, BEDROCK} & set(s.actions)
        assert (s.backend is not None) == bool(backend_specific), s.policy


def test_only_exec_channel_statements_are_guarded_by_admission_exec_enabled():
    for s in _ecs_statements():
        assert s.exec_only == bool(EXEC_CHANNELS & set(s.actions)), s.policy


def test_only_the_xray_statement_is_guarded_by_enable_tracing():
    for s in _ecs_statements():
        assert s.tracing_only == any(a.startswith("xray:") for a in s.actions), s.policy


# ---------------------------------------------------------------------------
# Trust policy and inputs
# ---------------------------------------------------------------------------


def test_every_role_trusts_only_ecs_tasks_in_this_account():
    for _, body in _blocks(_source(), r'resource\s+"aws_iam_role"\s+"\w+"'):
        assert _entries(body)["assume_role_policy"] == "local.ecs_tasks_assume_role_policy"
    trust = _entries(_block(_source(), r"locals"))["ecs_tasks_assume_role_policy"]
    (statement,) = _statements(trust)
    assert _literal(statement["Effect"]) == "Allow"
    assert _entries(_enclosed(statement["Principal"], 0)) == {
        "Service": '"ecs-tasks.amazonaws.com"'
    }
    assert _literal(statement["Action"]) == "sts:AssumeRole"
    condition = _entries(_enclosed(statement["Condition"], 0))
    assert list(condition) == ["StringEquals"]
    assert _entries(_enclosed(condition["StringEquals"], 0)) == {
        "aws:SourceAccount": "data.aws_caller_identity.current.account_id"
    }
    assert _blocks(_source(), r'data\s+"aws_caller_identity"\s+"current"')


def test_only_the_gpu_role_trusts_ec2():
    root = _root_source()
    root_locals = {}
    for _, body in _blocks(root, r"\blocals"):
        root_locals |= _entries(body)
    principals = {}
    for header, body in _blocks(root, r'resource\s+"aws_iam_role"\s+"([^"]+)"'):
        trust = _entries(body)["assume_role_policy"]
        if trust.startswith("local."):
            trust = root_locals[trust.removeprefix("local.")]
        principals[header[1]] = [
            _entries(_enclosed(statement["Principal"], 0)) for statement in _statements(trust)
        ]
    ecs_tasks = [{"Service": '"ecs-tasks.amazonaws.com"'}]
    assert principals == {
        "execution": ecs_tasks,
        "task": ecs_tasks,
        "gpu": [{"Service": '"ec2.amazonaws.com"'}],
    }


ARNS = {
    "ecr_repository_arn": (
        "arn:aws:ecr:us-east-1:111111111111:repository/ai-systems-lab-01",
        "arn:aws:ecr:us-east-1:111111111111:repository/*",
    ),
    "bedrock_model_arn": (
        "arn:aws:bedrock:us-east-1::foundation-model/example.text-model-v1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/*",
    ),
}


def test_iam_tf_declares_exactly_the_arns_this_stage_does_not_create():
    # The ARNs from 01-data and 01-platform, the Auto Scaling group's included, are declared
    # in variables.tf and checked in test_serving_layers.py.
    assert sorted(re.findall(r'variable\s+"(\w+)"', _source())) == sorted(ARNS)


@pytest.mark.parametrize("name", ARNS)
def test_arn_variables_reject_wildcards(name):
    validation = _block(_block(_source(), rf'variable\s+"{name}"'), r"validation")
    pattern = re.search(r'regex\("([^"]+)"', _entries(validation)["condition"])
    assert pattern, f"{name} validation has no regex"
    single, wildcard = ARNS[name]
    assert re.search(pattern[1], single)
    assert not re.search(pattern[1], wildcard)

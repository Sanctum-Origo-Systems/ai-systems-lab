"""Offline guards on stage 01's network: no terraform binary, AWS or network needed.

The test reads every top-level .tf file in every deploy/terraform/01-* root (the files
terraform loads), checks the internal ALB, its two listeners and their target
groups, and turns every security group rule, in whichever form it is written, into
one normalised Rule so the rule set can be compared against the spec.

The ALB, the security groups and the cluster are in 01-platform and the ECS services in
01-serving. A check on how a service uses one of them has two sides: the variable the
service uses, and the 01-platform output that gives that variable its value.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

TERRAFORM = Path(__file__).resolve().parent.parent
DATA = TERRAFORM / "01-data"
PLATFORM = TERRAFORM / "01-platform"
SERVING = TERRAFORM / "01-serving"
OPEN_TO_CLOSE = {"{": "}", "[": "]", "(": ")"}
OPEN_CIDRS = {"0.0.0.0/0", "::/0"}
LISTENER_PORT = 80
ADMISSION_PORT = 8080
VLLM_PORT = 8000
HTTPS = 443
# The stage's three security groups, by resource name.
ALB_GROUP, TASK_GROUP, GPU_GROUP = "alb", "admission", "gpu"
# Every security group rule in the stage: name -> (group, direction, port, only peer).
EXPECTED_RULES = {
    "alb_from_admission": (ALB_GROUP, "ingress", LISTENER_PORT, f"sg:{TASK_GROUP}"),
    "alb_vllm_from_admission": (ALB_GROUP, "ingress", VLLM_PORT, f"sg:{TASK_GROUP}"),
    "alb_to_admission": (ALB_GROUP, "egress", ADMISSION_PORT, f"sg:{TASK_GROUP}"),
    "alb_to_gpu": (ALB_GROUP, "egress", VLLM_PORT, f"sg:{GPU_GROUP}"),
    "admission_from_alb": (TASK_GROUP, "ingress", ADMISSION_PORT, f"sg:{ALB_GROUP}"),
    "admission_https": (TASK_GROUP, "egress", HTTPS, "cidr:0.0.0.0/0"),
    "admission_to_alb": (TASK_GROUP, "egress", LISTENER_PORT, f"sg:{ALB_GROUP}"),
    "admission_to_alb_vllm": (TASK_GROUP, "egress", VLLM_PORT, f"sg:{ALB_GROUP}"),
    "gpu_from_alb": (GPU_GROUP, "ingress", VLLM_PORT, f"sg:{ALB_GROUP}"),
    "gpu_https": (GPU_GROUP, "egress", HTTPS, "cidr:0.0.0.0/0"),
}
# Listener name -> (port, the target group its default action forwards to).
LISTENERS = {"http": (LISTENER_PORT, "admission"), "vllm": (VLLM_PORT, "vllm")}
# The settings of each target group, without its health check.
TARGET_GROUPS = {
    "admission": {
        "name": '"${local.name}-admission"',
        "port": str(ADMISSION_PORT),
        "protocol": '"HTTP"',
        "target_type": '"ip"',
        "vpc_id": "var.vpc_id",
    },
    "vllm": {
        "name": '"${local.name}-vllm"',
        "port": str(VLLM_PORT),
        "protocol": '"HTTP"',
        "target_type": '"instance"',
        "vpc_id": "var.vpc_id",
        "deregistration_delay": "120",
    },
}
HEALTH_CHECK_PATHS = {"admission": "/healthz", "vllm": "/health"}
# The checkov rule that flags plain HTTP on a target group, which is also the protocol
# of its health check.
HEALTH_CHECK_RULE = "CKV_AWS_378"
SKIP = re.compile(r"#\s*checkov:skip=(?P<id>[^:\s]*):?(?P<reason>.*)$")


# ---------------------------------------------------------------------------
# A small reader for the HCL subset the 01-* roots use.
# ---------------------------------------------------------------------------


def _strip_comments(text: str) -> str:
    """Blank out comment lines, keeping the line count so offsets map back to raw text."""
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _raw() -> str:
    """Every .tf file in every 01-* root."""
    files = sorted(TERRAFORM.glob("01-*/*.tf"))
    needed = {DATA / "main.tf", PLATFORM / "alb.tf", SERVING / "ecs.tf"}
    assert needed <= set(files), f"missing {needed - set(files)}"
    return "\n".join(p.read_text() for p in files)


def _source() -> str:
    return _strip_comments(_raw())


def _root_source(root: Path) -> str:
    """Every .tf file in one root, for names that more than one root declares."""
    return "\n".join(_strip_comments(p.read_text()) for p in sorted(root.glob("*.tf")))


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


def _close(text: str, start: int) -> int:
    """Index of the bracket that closes the one at text[start]."""
    assert text[start] in OPEN_TO_CLOSE, f"no bracket at {start}"
    for i, ch, depth in _scan(text[start:]):
        if depth == 0 and i > 0:
            assert ch == OPEN_TO_CLOSE[text[start]], f"mismatched bracket {ch}"
            return start + i
    raise AssertionError("unbalanced brackets")


def _enclosed(text: str, start: int) -> str:
    return text[start + 1 : _close(text, start)]


def _blocks(source: str, header: str) -> list[tuple[re.Match, str]]:
    """(header match, body) for every block whose header matches the regex `header`."""
    return [(m, _enclosed(source, m.end() - 1)) for m in re.finditer(header + r"\s*\{", source)]


def _block(source: str, header: str) -> str:
    blocks = _blocks(source, header)
    assert len(blocks) == 1, f"expected exactly one block matching {header!r}, got {len(blocks)}"
    return blocks[0][1]


def _resources(source: str, resource_type: str) -> dict[str, str]:
    """Body of every `resource "<resource_type>" "<name>"` block, keyed by name."""
    blocks = _blocks(source, rf'resource\s+"{resource_type}"\s+"(\w+)"')
    return {m[1]: body for m, body in blocks}


def _only_resource(source: str, resource_type: str) -> tuple[str, str]:
    found = _resources(source, resource_type)
    assert len(found) == 1, f"expected exactly one {resource_type}, got {sorted(found)}"
    (item,) = found.items()
    return item


def _split_top_level(text: str, separators: str) -> list[str]:
    """Split text on any of `separators` that sit outside every bracket and string."""
    cuts = [i for i, ch, depth in _scan(text) if depth == 0 and ch in separators]
    bounds = zip([-1, *cuts], [*cuts, len(text)], strict=True)
    parts = [text[start + 1 : end].strip() for start, end in bounds]
    return [part for part in parts if part]


def _entries(body: str) -> dict[str, str]:
    """The top-level `key = value` entries of a block body. Nested blocks are skipped."""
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


def _unquote(value: str) -> str:
    """A plain string literal's contents; any other expression unchanged."""
    match = re.fullmatch(r'"([^"$]*)"', value)
    return match[1] if match else value


def _port(value: str | None) -> int | str | None:
    if value is None:
        return None
    value = _unquote(value)
    return int(value) if re.fullmatch(r"-?\d+", value) else value


# ---------------------------------------------------------------------------
# Security group rules, normalised across the three ways terraform can write them.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    form: str  # "inline", "vpc_rule" (aws_vpc_security_group_*_rule) or "sg_rule"
    name: str
    group: str  # name of the aws_security_group the rule belongs to
    direction: str  # "ingress" or "egress"
    protocol: str
    from_port: int | str | None
    to_port: int | str | None
    peers: tuple[str, ...]  # "sg:<name>", "cidr:<value>" or "prefix_list:<value>"
    description: str | None

    @property
    def shape(self) -> tuple:
        return (self.group, self.direction, self.protocol, self.from_port, self.to_port)


def _group(expr: str) -> str:
    match = re.fullmatch(r"aws_security_group\.(\w+)\.id", expr)
    return match[1] if match else expr


def _protocol(value: str) -> str:
    value = _unquote(value).lower()
    return "tcp" if value == "6" else value


def _peers(entries: dict[str, str], keys: dict[str, str], own_group: str) -> tuple[str, ...]:
    peers = []
    for key, kind in keys.items():
        for item in _items(entries[key]) if key in entries else []:
            value = _group(item) if kind == "sg" else _unquote(item)
            peers.append(f"{kind}:{value}")
    if entries.get("self") == "true":
        peers.append(f"sg:{own_group}")
    return tuple(peers)


LIST_PEERS = {
    "cidr_blocks": "cidr",
    "ipv6_cidr_blocks": "cidr",
    "prefix_list_ids": "prefix_list",
    "security_groups": "sg",
    "source_security_group_id": "sg",
}
VPC_RULE_PEERS = {
    "cidr_ipv4": "cidr",
    "cidr_ipv6": "cidr",
    "prefix_list_id": "prefix_list",
    "referenced_security_group_id": "sg",
}


def _rule(form: str, name: str, group: str, direction: str, entries: dict[str, str]) -> Rule:
    if form == "vpc_rule":
        protocol_key, peer_keys = "ip_protocol", VPC_RULE_PEERS
    else:
        protocol_key, peer_keys = "protocol", LIST_PEERS
    description = entries.get("description")
    return Rule(
        form=form,
        name=name,
        group=group,
        direction=direction,
        protocol=_protocol(entries.get(protocol_key, '""')),
        from_port=_port(entries.get("from_port")),
        to_port=_port(entries.get("to_port")),
        peers=_peers(entries, peer_keys, group),
        description=_unquote(description) if description else None,
    )


def _rules(source: str) -> list[Rule]:
    rules = []
    for group, body in _resources(source, "aws_security_group").items():
        for direction in ("ingress", "egress"):
            for i, (_, block) in enumerate(_blocks(body, rf"(?m)^\s*{direction}")):
                name = f"{group}.{direction}[{i}]"
                rules.append(_rule("inline", name, group, direction, _entries(block)))
    for direction in ("ingress", "egress"):
        resource_type = f"aws_vpc_security_group_{direction}_rule"
        for name, body in _resources(source, resource_type).items():
            entries = _entries(body)
            group = _group(entries["security_group_id"])
            rules.append(_rule("vpc_rule", name, group, direction, entries))
    for name, body in _resources(source, "aws_security_group_rule").items():
        entries = _entries(body)
        direction = _unquote(entries["type"])
        group = _group(entries["security_group_id"])
        rules.append(_rule("sg_rule", name, group, direction, entries))
    return rules


def _open_ingress(source: str) -> list[str]:
    return [
        f"{rule.name}: {peer}"
        for rule in _rules(source)
        if rule.direction == "ingress"
        for peer in rule.peers
        if peer.removeprefix("cidr:") in OPEN_CIDRS
    ]


# ---------------------------------------------------------------------------
# The pieces of the stage the rules are checked against.
# ---------------------------------------------------------------------------


def _handed_over(value: str) -> str:
    """What a `var.<name>` in 01-serving stands for: 01-platform's output of the same name."""
    match = re.fullmatch(r"var\.(\w+)", value)
    assert match, f"{value} is not a variable"
    assert _blocks(_root_source(SERVING), rf'variable\s+"{match[1]}"'), f"{value} is undeclared"
    return _entries(_block(_root_source(PLATFORM), rf'output\s+"{match[1]}"'))["value"]


def _alb() -> tuple[str, dict[str, str]]:
    name, body = _only_resource(_source(), "aws_lb")
    return name, _entries(body)


def _groups() -> tuple[str, str]:
    """(ALB security group, admission task security group) names."""
    groups = set(_resources(_source(), "aws_security_group"))
    expected = {ALB_GROUP, TASK_GROUP, GPU_GROUP}
    assert groups == expected, f"expected groups {sorted(expected)}, got {sorted(groups)}"
    (alb_group,) = [_group(g) for g in _items(_alb()[1]["security_groups"])]
    assert alb_group == ALB_GROUP, f"the ALB uses {alb_group}, not {ALB_GROUP}"
    return ALB_GROUP, TASK_GROUP


# ---------------------------------------------------------------------------
# ALB, listeners and target groups
# ---------------------------------------------------------------------------


def _nested_blocks(body: str) -> list[str]:
    """The type of every block directly inside a top-level resource."""
    return re.findall(r'(?m)^  (\w+)(?: "\w+")?\s*\{', body)


def test_load_balancer_is_internal_alb_in_private_subnets():
    types = set(re.findall(r'resource\s+"(aws_alb\w*)"', _source()))
    assert types == set(), "use the aws_lb* resource names so these checks see every LB"
    _, alb = _alb()
    assert alb["internal"] == "true"
    assert _unquote(alb["load_balancer_type"]) == "application"
    assert alb["subnets"] == "var.private_subnet_ids"


def test_the_listeners_are_exactly_the_two_expected_and_have_no_rules():
    alb_name, _ = _alb()
    listeners = _resources(_source(), "aws_lb_listener")
    assert sorted(listeners) == sorted(LISTENERS)
    for name, (port, target_group) in LISTENERS.items():
        body = listeners[name]
        assert _entries(body) == {
            "load_balancer_arn": f"aws_lb.{alb_name}.arn",
            "port": str(port),
            "protocol": '"HTTP"',
        }, name
        assert _nested_blocks(body) == ["default_action"], name
        assert _entries(_block(body, r"(?m)^\s*default_action")) == {
            "type": '"forward"',
            "target_group_arn": f"aws_lb_target_group.{target_group}.arn",
        }, name
    assert _resources(_source(), "aws_lb_listener_rule") == {}, "rules could bypass the default"


def test_the_target_groups_are_exactly_the_two_expected():
    target_groups = _resources(_source(), "aws_lb_target_group")
    assert sorted(target_groups) == sorted(TARGET_GROUPS)
    for name, settings in TARGET_GROUPS.items():
        body = target_groups[name]
        entries = _entries(body)
        assert _object(entries.pop("tags")) == {"Name": settings["name"]}, name
        assert entries == settings, name
        assert _nested_blocks(body) == ["health_check"], name
        # The ALB may only reach its targets on the traffic port, so the check must use it.
        assert _entries(_block(body, r"(?m)^\s*health_check")) == {
            "path": f'"{HEALTH_CHECK_PATHS[name]}"',
            "port": '"traffic-port"',
            "protocol": '"HTTP"',
            "matcher": '"200"',
        }, name


def _skips_in(resource_type: str, name: str) -> list[re.Match]:
    """checkov skip comments inside the body of one resource."""
    source, raw_lines = _source(), _raw().splitlines()
    (match,) = list(re.finditer(rf'resource\s+"{resource_type}"\s+"{name}"\s*\{{', source))
    first = source.count("\n", 0, match.end())
    last = source.count("\n", 0, _close(source, match.end() - 1))
    lines = raw_lines[first : last + 1]
    return [m for line in lines if (m := SKIP.search(line))]


@pytest.mark.parametrize("listener", LISTENERS)
def test_health_check_rule_skip_is_inline_with_a_reason(listener):
    _, target_group = LISTENERS[listener]
    skips = _skips_in("aws_lb_target_group", target_group) + _skips_in("aws_lb_listener", listener)
    found = [m for m in skips if m["id"] == HEALTH_CHECK_RULE]
    assert len(found) == 1, f"expected one {HEALTH_CHECK_RULE} skip in target group or listener"
    assert found[0]["reason"].strip(), found[0].group(0)


def test_every_checkov_skip_has_id_and_reason():
    skips = [m for line in _raw().splitlines() if (m := SKIP.search(line))]
    assert skips
    for skip in skips:
        assert re.fullmatch(r"CKV2?_AWS_\d+", skip["id"]), skip.group(0)
        assert skip["reason"].strip(), skip.group(0)


# ---------------------------------------------------------------------------
# Security groups
# ---------------------------------------------------------------------------


def test_no_ingress_rule_is_open_to_the_internet():
    assert _rules(_source()), "no 01-* root defines a security group rule"
    assert _open_ingress(_source()) == []


def test_open_ingress_scan_covers_every_rule_form():
    source = """
    resource "aws_security_group" "inline" {
      ingress {
        protocol    = "tcp"
        from_port   = 80
        to_port     = 80
        cidr_blocks = ["10.0.0.0/8", "0.0.0.0/0"]
      }
      egress {
        protocol    = "tcp"
        from_port   = 443
        to_port     = 443
        cidr_blocks = ["0.0.0.0/0"]
      }
    }
    resource "aws_vpc_security_group_ingress_rule" "v4" {
      security_group_id = aws_security_group.inline.id
      ip_protocol       = "tcp"
      from_port         = 80
      to_port           = 80
      cidr_ipv4         = "0.0.0.0/0"
    }
    resource "aws_vpc_security_group_ingress_rule" "v6" {
      security_group_id = aws_security_group.inline.id
      ip_protocol       = "tcp"
      from_port         = 80
      to_port           = 80
      cidr_ipv6         = "::/0"
    }
    resource "aws_security_group_rule" "legacy" {
      type              = "ingress"
      security_group_id = aws_security_group.inline.id
      protocol          = "tcp"
      from_port         = 80
      to_port           = 80
      ipv6_cidr_blocks  = ["::/0"]
    }
    """
    assert sorted(_open_ingress(source)) == [
        "inline.ingress[0]: cidr:0.0.0.0/0",
        "legacy: cidr:::/0",
        "v4: cidr:0.0.0.0/0",
        "v6: cidr:::/0",
    ]


def test_rules_use_one_form_and_every_rule_has_a_description():
    rules = _rules(_source())
    forms = {rule.form for rule in rules}
    assert forms in ({"inline"}, {"vpc_rule"}), f"mixed or legacy rule forms: {forms}"
    for rule in rules:
        assert rule.description and rule.description.strip(), f"{rule.name} has no description"


def test_no_rule_is_ipv6_open_or_all_protocols_or_all_ports():
    for rule in _rules(_source()):
        assert "::/0" not in {p.removeprefix("cidr:") for p in rule.peers}, rule.name
        assert rule.protocol not in ("-1", "all"), rule.name
        assert isinstance(rule.from_port, int) and isinstance(rule.to_port, int), rule.name
        assert not (rule.from_port <= 1 and rule.to_port >= 65535), rule.name


def test_only_open_rules_are_task_and_gpu_https_egress():
    # The decided egress path is NAT: AWS APIs sit at public addresses, so admission tasks
    # and the GPU instance need HTTPS beyond the VPC. Only those two rules may be open.
    _, task_group = _groups()
    open_rules = [r for r in _rules(_source()) if "cidr:0.0.0.0/0" in r.peers]
    assert sorted((r.name, r.shape) for r in open_rules) == [
        ("admission_https", (task_group, "egress", "tcp", HTTPS, HTTPS)),
        ("gpu_https", (GPU_GROUP, "egress", "tcp", HTTPS, HTTPS)),
    ]


def test_the_three_groups_have_exactly_the_expected_rules():
    _groups()  # the stage holds exactly the three named groups
    # Sorted lists, not dicts: two rules of different types may share a name.
    assert sorted((r.name, r.shape, r.peers) for r in _rules(_source())) == sorted(
        (name, (group, direction, "tcp", port, port), (peer,))
        for name, (group, direction, port, peer) in EXPECTED_RULES.items()
    )


def test_vllm_port_rules_have_one_group_as_their_only_peer():
    rules = [r for r in _rules(_source()) if r.from_port <= VLLM_PORT <= r.to_port]
    assert len(rules) == 4, [r.name for r in rules]
    for rule in rules:
        assert [peer.split(":")[0] for peer in rule.peers] == ["sg"], f"{rule.name}: {rule.peers}"


def test_rules_only_target_the_three_groups():
    groups = {*_groups(), GPU_GROUP}
    for rule in _rules(_source()):
        assert rule.group in groups, f"{rule.name} is on {rule.group}"


def test_only_the_task_group_skips_the_unattached_group_check():
    # Its users are in another root, which checkov can't see. That they do use it is checked
    # in test_service_runs_in_private_subnets_with_the_task_group.
    skipped = [
        group
        for group in (ALB_GROUP, TASK_GROUP, GPU_GROUP)
        if any(m["id"] == "CKV2_AWS_5" for m in _skips_in("aws_security_group", group))
    ]
    assert skipped == [TASK_GROUP]


def test_groups_live_in_the_input_vpc():
    for name, body in _resources(_source(), "aws_security_group").items():
        assert _entries(body)["vpc_id"] == "var.vpc_id", name


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("root", "name"),
    [(PLATFORM, "vpc_id"), (PLATFORM, "private_subnet_ids"), (SERVING, "private_subnet_ids")],
    ids=lambda value: value.name if isinstance(value, Path) else value,
)
def test_network_variables_have_no_default(root, name):
    assert "default" not in _entries(_block(_root_source(root), rf'variable\s+"{name}"'))


# ---------------------------------------------------------------------------
# ECS hardening: cluster, task definitions and services.
# ---------------------------------------------------------------------------

SERVICES = ("admission", "worker", "autoscaler")
NON_ROOT_USER = "10001:10001"
SIDECAR_USER = "4317:4317"
SIDECAR = re.compile(r'local\.adot_container\["(\w+)"\]')
IMAGE_FORM = re.compile(r'"\$\{var\.(\w+)\}@\$\{var\.(\w+)\}"')
SIDECAR_IMAGE = '"public.ecr.aws/aws-observability/aws-otel-collector@${var.adot_image_digest}"'
CONTAINER_INSIGHTS_RULE = "CKV_AWS_65"
FAKE_DIGEST = "sha256:" + "0123456789abcdef" * 4
FAKE_REPOSITORY_URL = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01"


def _object(value: str) -> dict[str, str]:
    """The entries of a `{ ... }` object expression."""
    assert value.startswith("{"), f"expected an object, got {value}"
    return _entries(_enclosed(value, 0))


def _variables_tf() -> str:
    path = SERVING / "variables.tf"
    assert path.is_file(), f"missing {path}"
    return _strip_comments(path.read_text())


def _variable(name: str) -> str:
    """Body of a variable declared in 01-serving's variables.tf."""
    return _block(_variables_tf(), rf'variable\s+"{name}"')


def _validation_regex(name: str) -> str:
    """The regex in a variable's `can(regex("..."))` validation, with HCL escapes undone."""
    validation = _entries(_block(_variable(name), r"validation"))
    match = re.search(r'regex\("((?:[^"\\]|\\.)*)"', validation["condition"])
    assert match, f"{name} validation has no regex"
    return match[1].replace("\\\\", "\\")


def _services() -> dict[str, str]:
    found = _resources(_source(), "aws_ecs_service")
    assert sorted(found) == sorted(SERVICES), sorted(found)
    return found


def _task_definitions() -> dict[str, str]:
    found = _resources(_source(), "aws_ecs_task_definition")
    assert sorted(found) == sorted(SERVICES), sorted(found)
    return found


def _containers(task_definition: str) -> list[dict[str, str]]:
    """Each container in a task definition's jsonencode'd container_definitions.

    A container is written in place or as local.adot_container["<service>"], the sidecar.
    """
    match = re.search(r"container_definitions\s*=\s*jsonencode\(\s*\[", task_definition)
    assert match, "container_definitions must be written as jsonencode([...]) so it can be read"
    items = _items(task_definition[match.end() - 1 :])
    return [_sidecar(m[1]) if (m := SIDECAR.fullmatch(item)) else _object(item) for item in items]


def _sidecar(service: str) -> dict[str, str]:
    """The container that local.adot_container holds for every service in SERVICES."""
    assert service in SERVICES, service
    source = _strip_comments((SERVING / "observability.tf").read_text())
    containers = _entries(_block(source, r"(?m)^locals"))["adot_container"]
    each = r"\{\s*for service, config in local\.adot_config : service => (\{.*\})\s*\}"
    match = re.fullmatch(each, containers, re.DOTALL)
    assert match, "adot_container must map each service to one container object"
    return _object(match[1])


def _pair(task_definition: str, service: str) -> tuple[dict[str, str], dict[str, str]]:
    """(service container, sidecar). Fails on a third container, or on another order."""
    containers = _containers(task_definition)
    names = [_unquote(container["name"]) for container in containers]
    assert names == [service, "adot"], f"{service} has containers {names}"
    assert f'local.adot_container["{service}"]' in task_definition, "another service's sidecar"
    return containers[0], containers[1]


def _container(service: str) -> dict[str, str]:
    return _pair(_task_definitions()[service], service)[0]


def _network(service: str) -> dict[str, str]:
    return _entries(_block(_services()[service], r"(?m)^\s*network_configuration"))


def _image_problems(source: str) -> list[str]:
    """Every image value that is not `"${var.<repository>}@${var.<digest>}"` or the sidecar's.

    Anything else, a literal tag such as :latest included, is reported.
    """
    images = re.findall(r'(?m)^\s*"?image"?\s*=\s*(.+?)\s*$', source)
    return [i for i in images if not IMAGE_FORM.fullmatch(i) and i != SIDECAR_IMAGE]


def test_no_resource_assigns_a_public_ip():
    values = re.findall(r"\bassign_public_ip\s*=\s*(\S+)", _source())
    assert values, "no ECS service sets assign_public_ip"
    assert set(values) == {"false"}, values
    for flag in ("map_public_ip_on_launch", "associate_public_ip_address"):
        assert not re.search(rf"\b{flag}\s*=\s*true", _source()), flag
    for service in SERVICES:
        assert _network(service).get("assign_public_ip") == "false", service


def test_ecs_exec_follows_the_variable_on_admission_only():
    variable = _entries(_variable("admission_exec_enabled"))
    assert variable["type"] == "bool"
    assert variable["default"] == "false"
    services = _services()
    admission = _entries(services["admission"])
    assert admission["enable_execute_command"] == "var.admission_exec_enabled"
    for service in ("worker", "autoscaler"):
        assert _entries(services[service]).get("enable_execute_command", "false") == "false"


def test_worker_and_autoscaler_are_always_read_only_and_admission_follows_exec():
    # ECS Exec needs a writable root, so admission is read-only exactly when Exec is off.
    assert _container("worker")["readonlyRootFilesystem"] == "true"
    assert _container("autoscaler")["readonlyRootFilesystem"] == "true"
    assert _container("admission")["readonlyRootFilesystem"] == "!var.admission_exec_enabled"


@pytest.mark.parametrize("service", SERVICES)
def test_task_has_the_service_container_then_the_sidecar_and_no_third(service):
    task_definition = _task_definitions()[service]
    _pair(task_definition, service)
    sidecar = f'local.adot_container["{service}"],'
    assert task_definition.count(sidecar) == 1
    other = next(s for s in SERVICES if s != service)
    for changed in (
        f'{sidecar}\n{{ name = "extra" }},',
        f"{sidecar}\n{sidecar}",
        f'local.adot_container["{other}"],',
        "",
    ):
        with pytest.raises(AssertionError):
            _pair(task_definition.replace(sidecar, changed), service)


@pytest.mark.parametrize("service", SERVICES)
def test_containers_run_as_non_root_and_drop_all_capabilities(service):
    pair = _pair(_task_definitions()[service], service)
    for container, user in zip(pair, (NON_ROOT_USER, SIDECAR_USER), strict=True):
        assert _unquote(container["user"]) == user
        capabilities = _object(_object(container["linuxParameters"])["capabilities"])
        assert [_unquote(c) for c in _items(capabilities["drop"])] == ["ALL"]
        assert "add" not in capabilities
        assert "privileged" not in container


@pytest.mark.parametrize("service", SERVICES)
def test_only_the_service_container_is_essential(service):
    container, sidecar = _pair(_task_definitions()[service], service)
    assert (container["essential"], sidecar["essential"]) == ("true", "false")


@pytest.mark.parametrize("service", SERVICES)
def test_sidecar_is_read_only_with_no_mounts_and_no_ports(service):
    _, sidecar = _pair(_task_definitions()[service], service)
    assert sidecar["readonlyRootFilesystem"] == "true"
    assert {"mountPoints", "volumesFrom", "portMappings"} & set(sidecar) == set()


def test_no_container_is_privileged_and_admission_has_an_init_process():
    assert "privileged" not in _source()
    linux = _object(_container("admission")["linuxParameters"])
    assert linux["initProcessEnabled"] == "true"


@pytest.mark.parametrize("service", SERVICES)
def test_task_mounts_an_ephemeral_tmp_volume(service):
    volumes = _blocks(_task_definitions()[service], r"(?m)^\s*volume")
    # A volume with no nested configuration block is Fargate's ephemeral task storage.
    assert [_entries(body) for _, body in volumes] == [{"name": '"tmp"'}]
    assert all("{" not in body for _, body in volumes)
    mounts = [_object(m) for m in _items(_container(service)["mountPoints"])]
    assert mounts == [{"sourceVolume": '"tmp"', "containerPath": '"/tmp"', "readOnly": "false"}]


@pytest.mark.parametrize("service", SERVICES)
def test_container_runs_its_service_module(service):
    command = [_unquote(c) for c in _items(_container(service)["command"])]
    assert command == ["python", "-m", f"lab_serving.{service}"]


@pytest.mark.parametrize("service", SERVICES)
def test_images_are_a_repository_at_a_digest_variable(service):
    container, sidecar = _pair(_task_definitions()[service], service)
    match = IMAGE_FORM.fullmatch(container["image"])
    assert match, container["image"]
    assert (match[1], match[2]) == ("ecr_repository_url", "serving_image_digest")
    assert sidecar["image"] == SIDECAR_IMAGE
    for name in (*match.groups(), "adot_image_digest"):
        assert "default" not in _entries(_variable(name)), name


def test_no_image_carries_a_tag():
    assert _image_problems(_source()) == []
    assert ":latest" not in _raw()


def test_image_scan_rejects_tags_and_literals():
    source = """
      image = "${var.ecr_repository_url}@${var.serving_image_digest}"
      image = "${var.ecr_repository_url}:latest"
      image = "111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01:v1"
      "image" = "${var.ecr_repository_url}@${var.serving_image_digest}:latest"
      image = local.image
      image = "public.ecr.aws/aws-observability/aws-otel-collector@${var.adot_image_digest}"
      image = "public.ecr.aws/aws-observability/aws-otel-collector:latest"
    """
    assert _image_problems(source) == [
        '"${var.ecr_repository_url}:latest"',
        '"111111111111.dkr.ecr.us-east-1.amazonaws.com/ai-systems-lab-01:v1"',
        '"${var.ecr_repository_url}@${var.serving_image_digest}:latest"',
        "local.image",
        '"public.ecr.aws/aws-observability/aws-otel-collector:latest"',
    ]


def test_digest_variable_accepts_only_a_sha256_digest():
    pattern = _validation_regex("serving_image_digest")
    assert re.search(pattern, FAKE_DIGEST)
    for bad in ("latest", "v1.2.0", FAKE_DIGEST.upper(), FAKE_DIGEST[:-1], FAKE_DIGEST + "0"):
        assert not re.search(pattern, bad), bad


def test_repository_url_variable_accepts_only_an_untagged_ecr_url():
    pattern = _validation_regex("ecr_repository_url")
    assert re.search(pattern, FAKE_REPOSITORY_URL)
    for bad in (
        f"{FAKE_REPOSITORY_URL}:latest",
        f"{FAKE_REPOSITORY_URL}@{FAKE_DIGEST}",
        "registry.example.com/ai-systems-lab-01",
        "ai-systems-lab-01",
    ):
        assert not re.search(pattern, bad), bad


@pytest.mark.parametrize("service", SERVICES)
def test_task_definition_logs_with_awslogs_and_uses_existing_roles(service):
    task = _entries(_task_definitions()[service])
    assert task["execution_role_arn"] == "aws_iam_role.execution.arn"
    assert task["task_role_arn"] == f'aws_iam_role.task["{service}"].arn'
    # gpu is the EC2 instance role in 01-platform's gpu.tf; no task definition uses it.
    assert set(_resources(_source(), "aws_iam_role")) == {"execution", "task", "gpu"}
    log = _object(_container(service)["logConfiguration"])
    assert _unquote(log["logDriver"]) == "awslogs"
    assert _object(log["options"]) == {
        "awslogs-group": f'aws_cloudwatch_log_group.service["{service}"].name',
        "awslogs-region": "var.aws_region",
        "awslogs-stream-prefix": f'"{service}"',
    }
    assert "service" in _resources(_source(), "aws_cloudwatch_log_group")


@pytest.mark.parametrize("service", SERVICES)
def test_task_definition_is_fargate_with_variable_size(service):
    task = _entries(_task_definitions()[service])
    assert [_unquote(c) for c in _items(task["requires_compatibilities"])] == ["FARGATE"]
    assert _unquote(task["network_mode"]) == "awsvpc"
    for setting, default in (("cpu", "256"), ("memory", "512")):
        assert task[setting] == f"var.{service}_{setting}"
        variable = _entries(_variable(f"{service}_{setting}"))
        assert (variable["type"], variable["default"]) == ("number", default)


@pytest.mark.parametrize("service", SERVICES)
def test_desired_count_is_a_variable_defaulting_to_one(service):
    variable = _entries(_variable(f"{service}_desired_count"))
    assert variable["type"] == "number"
    assert variable["default"] == "1"
    assert _entries(_services()[service])["desired_count"] == f"var.{service}_desired_count"


@pytest.mark.parametrize("service", SERVICES)
def test_service_runs_in_private_subnets_with_the_task_group(service):
    _, task_group = _groups()
    network = _network(service)
    assert network["subnets"] == "var.private_subnet_ids"
    assert _handed_over(network["subnets"]) == "var.private_subnet_ids"
    assert _items(network["security_groups"]) == ["var.service_security_group_id"]
    groups = [_group(_handed_over(g)) for g in _items(network["security_groups"])]
    assert groups == [task_group]


@pytest.mark.parametrize("service", SERVICES)
def test_service_is_fargate_latest_with_rollback_on_the_one_cluster(service):
    cluster, _ = _only_resource(_source(), "aws_ecs_cluster")
    body = _services()[service]
    service_entries = _entries(body)
    assert service_entries["cluster"] == "var.ecs_cluster_arn"
    assert _handed_over(service_entries["cluster"]) == f"aws_ecs_cluster.{cluster}.arn"
    assert service_entries["task_definition"] == f"aws_ecs_task_definition.{service}.arn"
    assert _unquote(service_entries["launch_type"]) == "FARGATE"
    # LATEST is at or above 1.4.0, the minimum platform version for ECS Exec.
    assert _unquote(service_entries["platform_version"]) == "LATEST"
    breaker = _entries(_block(body, r"(?m)^\s*deployment_circuit_breaker"))
    assert breaker == {"enable": "true", "rollback": "true"}


def test_only_admission_is_behind_the_target_group_on_8080():
    services = _services()
    balancers = [_entries(b) for _, b in _blocks(services["admission"], r"(?m)^\s*load_balancer")]
    assert balancers == [
        {
            "target_group_arn": "var.admission_target_group_arn",
            "container_name": '"admission"',
            "container_port": str(ADMISSION_PORT),
        }
    ]
    target_group = _handed_over(balancers[0]["target_group_arn"])
    assert target_group == "aws_lb_target_group.admission.arn"
    mappings = [_object(m) for m in _items(_container("admission")["portMappings"])]
    assert mappings == [{"containerPort": str(ADMISSION_PORT), "protocol": '"tcp"'}]
    for service in ("worker", "autoscaler"):
        assert _blocks(services[service], r"(?m)^\s*load_balancer") == [], service
        assert "portMappings" not in _container(service), service


@pytest.mark.parametrize("service", SERVICES)
def test_container_env_comes_from_the_service_variable(service):
    variable = _entries(_variable(f"{service}_env"))
    assert variable["type"] == "map(string)"
    assert variable["default"] == "{}"
    # A for expression over a map iterates in key order, so the list is sorted by name.
    # tracing_env is empty unless enable_tracing; see test_serving_observability.py.
    env = rf'merge\(local\.container_env\["{service}"\], local\.tracing_env\)'
    pattern = (
        rf"\[\s*for\s+(\w+)\s*,\s*(\w+)\s+in\s+{env}\s*:"
        r"\s*\{\s*name\s*=\s*\1\s*,\s*value\s*=\s*\2\s*\}\s*\]"
    )
    environment = _container(service)["environment"]
    assert re.fullmatch(pattern, environment), environment


@pytest.mark.parametrize("service", SERVICES)
def test_fixed_env_is_merged_after_the_service_variable_so_it_wins(service):
    # The rendered environments are checked in test_serving_observability.py.
    ecs = _strip_comments((SERVING / "ecs.tf").read_text())
    env = _object(_entries(_block(ecs, r"(?m)^locals"))["container_env"])
    assert sorted(env) == sorted(SERVICES)
    call = re.fullmatch(r"merge\((.*)\)", env[service], re.DOTALL)
    assert call, env[service]
    first, *shared, fixed = _split_top_level(call[1], ",")
    assert first == f"var.{service}_env"
    assert shared and all(re.fullmatch(r"local\.\w+_env", item) for item in shared), shared
    listens_on = {"LAB_HTTP_HOST": '"0.0.0.0"', "LAB_HTTP_PORT": f'"{ADMISSION_PORT}"'}
    assert _object(fixed) == {
        "LAB_SERVICE_NAME": f'"{service}"',
        **(listens_on if service == "admission" else {}),
    }


def test_cluster_keeps_container_insights_off_and_logs_exec_by_default():
    _, body = _only_resource(_source(), "aws_ecs_cluster")
    assert _entries(_block(body, r"(?m)^\s*setting")) == {
        "name": '"containerInsights"',
        "value": '"disabled"',
    }
    exec_config = _entries(_block(body, r"(?m)^\s*execute_command_configuration"))
    assert exec_config == {"logging": '"DEFAULT"'}
    skips = [m for m in _skips_in("aws_ecs_cluster", r"\w+") if m["id"] == CONTAINER_INSIGHTS_RULE]
    assert len(skips) == 1 and skips[0]["reason"].strip()

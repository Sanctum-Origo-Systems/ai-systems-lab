"""Offline guards on the 01-serving network: no terraform binary, AWS or network needed.

The test reads every top-level .tf file in deploy/terraform/01-serving (the files
terraform loads), checks the internal ALB, its listener and the admission target
group, and turns every security group rule, in whichever form it is written, into
one normalised Rule so the rule set can be compared against the spec.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent / "01-serving"
OPEN_TO_CLOSE = {"{": "}", "[": "]", "(": ")"}
OPEN_CIDRS = {"0.0.0.0/0", "::/0"}
ADMISSION_PORT = 8080
HTTPS = 443
# The root's three security groups, by resource name.
ALB_GROUP, TASK_GROUP, GPU_GROUP = "alb", "admission", "gpu"
# The checkov rule that flags plain HTTP on a target group, which is also the protocol
# of its /healthz health check.
HEALTH_CHECK_RULE = "CKV_AWS_378"
SKIP = re.compile(r"#\s*checkov:skip=(?P<id>[^:\s]*):?(?P<reason>.*)$")


# ---------------------------------------------------------------------------
# A small reader for the HCL subset the 01-serving root uses.
# ---------------------------------------------------------------------------


def _strip_comments(text: str) -> str:
    """Blank out comment lines, keeping the line count so offsets map back to raw text."""
    return "\n".join(
        "" if line.lstrip().startswith(("#", "//")) else line for line in text.splitlines()
    )


def _raw() -> str:
    files = sorted(ROOT.glob("*.tf"))
    assert (ROOT / "alb.tf") in files, f"missing {ROOT / 'alb.tf'}"
    return "\n".join(p.read_text() for p in files)


def _source() -> str:
    return _strip_comments(_raw())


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
# The pieces of the root the rules are checked against.
# ---------------------------------------------------------------------------


def _alb() -> tuple[str, dict[str, str]]:
    name, body = _only_resource(_source(), "aws_lb")
    return name, _entries(body)


def _listener() -> tuple[str, str]:
    return _only_resource(_source(), "aws_lb_listener")


def _listener_port() -> int:
    port = _port(_entries(_listener()[1])["port"])
    assert isinstance(port, int), f"listener port must be a number literal, got {port}"
    return port


def _groups() -> tuple[str, str]:
    """(ALB security group, admission task security group) names."""
    groups = set(_resources(_source(), "aws_security_group"))
    expected = {ALB_GROUP, TASK_GROUP, GPU_GROUP}
    assert groups == expected, f"expected groups {sorted(expected)}, got {sorted(groups)}"
    (alb_group,) = [_group(g) for g in _items(_alb()[1]["security_groups"])]
    assert alb_group == ALB_GROUP, f"the ALB uses {alb_group}, not {ALB_GROUP}"
    return ALB_GROUP, TASK_GROUP


# ---------------------------------------------------------------------------
# ALB, listener and target group
# ---------------------------------------------------------------------------


def test_load_balancer_is_internal_alb_in_private_subnets():
    types = set(re.findall(r'resource\s+"(aws_alb\w*)"', _source()))
    assert types == set(), "use the aws_lb* resource names so these checks see every LB"
    _, alb = _alb()
    assert alb["internal"] == "true"
    assert _unquote(alb["load_balancer_type"]) == "application"
    assert alb["subnets"] == "var.private_subnet_ids"


def test_http_listener_forwards_to_admission_target_group():
    alb_name, _ = _alb()
    tg_name, _ = _only_resource(_source(), "aws_lb_target_group")
    assert tg_name == "admission"
    _, body = _listener()
    listener = _entries(body)
    assert listener["load_balancer_arn"] == f"aws_lb.{alb_name}.arn"
    assert _unquote(listener["protocol"]) == "HTTP"
    actions = _blocks(body, r"(?m)^\s*default_action")
    assert len(actions) == 1, "the listener needs exactly one default_action"
    action = _entries(actions[0][1])
    assert _unquote(action["type"]) == "forward"
    assert action.get("target_group_arn") == "aws_lb_target_group.admission.arn"
    assert _resources(_source(), "aws_lb_listener_rule") == {}, "rules could bypass the default"


def test_target_group_serves_8080_with_healthz_check():
    _, body = _only_resource(_source(), "aws_lb_target_group")
    target_group = _entries(body)
    assert _port(target_group["port"]) == ADMISSION_PORT
    assert _unquote(target_group["protocol"]) == "HTTP"
    assert target_group["vpc_id"] == "var.vpc_id"
    health_check = _entries(_block(body, r"(?m)^\s*health_check"))
    assert _unquote(health_check["path"]) == "/healthz"
    # The ALB may only reach tasks on 8080, so the check must use the traffic port.
    assert _port(health_check.get("port", '"traffic-port"')) in ("traffic-port", ADMISSION_PORT)


def _skips_in(resource_type: str) -> list[re.Match]:
    """checkov skip comments inside the body of the one resource of this type."""
    source, raw_lines = _source(), _raw().splitlines()
    (match,) = list(re.finditer(rf'resource\s+"{resource_type}"\s+"\w+"\s*\{{', source))
    first = source.count("\n", 0, match.end())
    last = source.count("\n", 0, _close(source, match.end() - 1))
    lines = raw_lines[first : last + 1]
    return [m for line in lines if (m := SKIP.search(line))]


def test_health_check_rule_skip_is_inline_with_a_reason():
    skips = _skips_in("aws_lb_target_group") + _skips_in("aws_lb_listener")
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
    assert _rules(_source()), "01-serving defines no security group rules"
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


def test_alb_group_has_one_ingress_rule_from_task_group_on_listener_port():
    alb_group, task_group = _groups()
    ingress = [r for r in _rules(_source()) if r.group == alb_group and r.direction == "ingress"]
    assert len(ingress) == 1, [r.name for r in ingress]
    (rule,) = ingress
    port = _listener_port()
    assert rule.shape == (alb_group, "ingress", "tcp", port, port)
    assert rule.peers == (f"sg:{task_group}",)


def test_alb_group_has_one_egress_rule_to_task_group_on_8080():
    alb_group, task_group = _groups()
    egress = [r for r in _rules(_source()) if r.group == alb_group and r.direction == "egress"]
    assert len(egress) == 1, [r.name for r in egress]
    (rule,) = egress
    assert rule.shape == (alb_group, "egress", "tcp", ADMISSION_PORT, ADMISSION_PORT)
    assert rule.peers == (f"sg:{task_group}",)


def test_task_group_has_one_ingress_rule_from_alb_group_on_8080():
    alb_group, task_group = _groups()
    ingress = [r for r in _rules(_source()) if r.group == task_group and r.direction == "ingress"]
    assert len(ingress) == 1, [r.name for r in ingress]
    (rule,) = ingress
    assert rule.shape == (task_group, "ingress", "tcp", ADMISSION_PORT, ADMISSION_PORT)
    assert rule.peers == (f"sg:{alb_group}",)


def test_task_group_egress_is_https_and_the_alb_tunnel():
    alb_group, task_group = _groups()
    port = _listener_port()
    egress = [r for r in _rules(_source()) if r.group == task_group and r.direction == "egress"]
    for rule in egress:
        assert len(rule.peers) == 1, f"{rule.name} must have exactly one peer: {rule.peers}"
    found = sorted((r.protocol, r.from_port, r.to_port, r.peers[0]) for r in egress)
    expected = [
        ("tcp", HTTPS, HTTPS, "cidr:0.0.0.0/0"),
        ("tcp", port, port, f"sg:{alb_group}"),
    ]
    assert found == sorted(expected)


def test_gpu_group_has_no_ingress_and_one_https_egress_rule():
    _groups()  # the root holds exactly the three named groups
    rules = [r for r in _rules(_source()) if r.group == GPU_GROUP]
    assert [(r.name, r.shape, r.peers) for r in rules] == [
        ("gpu_https", (GPU_GROUP, "egress", "tcp", HTTPS, HTTPS), ("cidr:0.0.0.0/0",))
    ]


def test_rules_only_target_the_three_groups():
    groups = {*_groups(), GPU_GROUP}
    for rule in _rules(_source()):
        assert rule.group in groups, f"{rule.name} is on {rule.group}"


def test_groups_live_in_the_input_vpc():
    for name, body in _resources(_source(), "aws_security_group").items():
        assert _entries(body)["vpc_id"] == "var.vpc_id", name


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["vpc_id", "private_subnet_ids"])
def test_network_variables_have_no_default(name):
    assert "default" not in _entries(_block(_source(), rf'variable\s+"{name}"'))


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
    path = ROOT / "variables.tf"
    assert path.is_file(), f"missing {path}"
    return _strip_comments(path.read_text())


def _variable(name: str) -> str:
    """Body of a variable declared in variables.tf."""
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
    source = _strip_comments((ROOT / "observability.tf").read_text())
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
    # gpu is the EC2 instance role in gpu.tf; no task definition uses it.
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
    assert [_group(g) for g in _items(network["security_groups"])] == [task_group]


@pytest.mark.parametrize("service", SERVICES)
def test_service_is_fargate_latest_with_rollback_on_the_one_cluster(service):
    cluster, _ = _only_resource(_source(), "aws_ecs_cluster")
    body = _services()[service]
    service_entries = _entries(body)
    assert service_entries["cluster"] == f"aws_ecs_cluster.{cluster}.id"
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
            "target_group_arn": "aws_lb_target_group.admission.arn",
            "container_name": '"admission"',
            "container_port": str(ADMISSION_PORT),
        }
    ]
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


def test_admission_fixed_env_is_merged_last_so_it_wins():
    ecs = _strip_comments((ROOT / "ecs.tf").read_text())
    env = _object(_entries(_block(ecs, r"(?m)^locals"))["container_env"])
    assert sorted(env) == sorted(SERVICES)
    assert env["worker"] == "var.worker_env"
    assert env["autoscaler"] == "var.autoscaler_env"
    merge = r"merge\(\s*var\.admission_env\s*,\s*(\{.*\})\s*\)"
    merged = re.fullmatch(merge, env["admission"], re.DOTALL)
    assert merged, env["admission"]
    assert _object(merged[1]) == {
        "LAB_HTTP_HOST": '"0.0.0.0"',
        "LAB_HTTP_PORT": f'"{ADMISSION_PORT}"',
    }


def test_cluster_keeps_container_insights_off_and_logs_exec_by_default():
    _, body = _only_resource(_source(), "aws_ecs_cluster")
    assert _entries(_block(body, r"(?m)^\s*setting")) == {
        "name": '"containerInsights"',
        "value": '"disabled"',
    }
    exec_config = _entries(_block(body, r"(?m)^\s*execute_command_configuration"))
    assert exec_config == {"logging": '"DEFAULT"'}
    skips = [m for m in _skips_in("aws_ecs_cluster") if m["id"] == CONTAINER_INSIGHTS_RULE]
    assert len(skips) == 1 and skips[0]["reason"].strip()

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
    assert len(groups) == 2, f"expected the ALB and task security groups, got {sorted(groups)}"
    (alb_group,) = [_group(g) for g in _items(_alb()[1]["security_groups"])]
    assert alb_group in groups, f"the ALB uses {alb_group}, not a group in this root"
    (task_group,) = groups - {alb_group}
    return alb_group, task_group


def _prefix_list() -> tuple[str, str]:
    """(data source name, name argument) of the S3 managed prefix list lookup."""
    blocks = _blocks(_source(), r'data\s+"aws_ec2_managed_prefix_list"\s+"(\w+)"')
    assert len(blocks) == 1, "expected exactly one aws_ec2_managed_prefix_list lookup"
    ((match, body),) = blocks
    return match[1], _entries(body)["name"]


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


def test_no_rule_is_open_or_all_protocols_or_all_ports():
    for rule in _rules(_source()):
        assert not OPEN_CIDRS & {p.removeprefix("cidr:") for p in rule.peers}, rule.name
        assert rule.protocol not in ("-1", "all"), rule.name
        assert isinstance(rule.from_port, int) and isinstance(rule.to_port, int), rule.name
        assert not (rule.from_port <= 1 and rule.to_port >= 65535), rule.name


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


def test_task_group_egress_is_vpc_endpoints_s3_and_the_alb_tunnel():
    alb_group, task_group = _groups()
    s3 = f"prefix_list:data.aws_ec2_managed_prefix_list.{_prefix_list()[0]}.id"
    port = _listener_port()
    egress = [r for r in _rules(_source()) if r.group == task_group and r.direction == "egress"]
    for rule in egress:
        assert len(rule.peers) == 1, f"{rule.name} must have exactly one peer: {rule.peers}"
    found = sorted((r.protocol, r.from_port, r.to_port, r.peers[0]) for r in egress)
    expected = [
        ("tcp", HTTPS, HTTPS, "cidr:var.vpc_cidr"),
        ("tcp", HTTPS, HTTPS, s3),
        ("tcp", port, port, f"sg:{alb_group}"),
    ]
    assert found == sorted(expected)


def test_rules_only_target_the_two_groups():
    groups = set(_groups())
    for rule in _rules(_source()):
        assert rule.group in groups, f"{rule.name} is on {rule.group}"


def test_groups_live_in_the_input_vpc():
    for name, body in _resources(_source(), "aws_security_group").items():
        assert _entries(body)["vpc_id"] == "var.vpc_id", name


def test_s3_prefix_list_is_looked_up_by_regional_name():
    _, name = _prefix_list()
    # The region comes from the provider or the region variable, never a literal.
    assert re.fullmatch(
        r'"com\.amazonaws\.\$\{(data\.aws_region\.\w+\.region|var\.aws_region)\}\.s3"', name
    ), name
    region = re.search(r"data\.aws_region\.(\w+)\.region", name)
    if region:
        assert _blocks(_source(), rf'data\s+"aws_region"\s+"{region[1]}"')
    assert not re.search(r"\bpl-[0-9a-f]+", _source()), "prefix list id is hard-coded"


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def test_vpc_cidr_is_required_and_validated():
    body = _block(_source(), r'variable\s+"vpc_cidr"')
    variable = _entries(body)
    assert variable["type"] == "string"
    assert "default" not in variable
    validation = _entries(_block(body, r"validation"))
    assert validation["condition"] == "can(cidrhost(var.vpc_cidr, 0))"
    assert _unquote(validation["error_message"]).strip()


@pytest.mark.parametrize("name", ["vpc_id", "vpc_cidr", "private_subnet_ids"])
def test_network_variables_have_no_default(name):
    assert "default" not in _entries(_block(_source(), rf'variable\s+"{name}"'))

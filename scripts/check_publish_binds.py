"""Fail when a compose file publishes a port anywhere other than loopback.

Published ports must bind a loopback address (127.0.0.0/8 or ::1), and only services
labelled `lab.publish: "loopback"` may publish at all, so datastores publish nothing by
default. Host networking bypasses port publishing entirely, so it is always a violation.
The check reads the normalized JSON from `docker compose config` with every profile
active, because Compose leaves out services whose profile is inactive. A file that yields
no services is a violation, so the check never passes on nothing.
"""

import ipaddress
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_GLOBS = ("deploy/compose/*.yaml", "0*/compose.yaml")
PUBLISH_LABEL = "lab.publish"
PUBLISH_LABEL_VALUE = "loopback"
LOOPBACK_V4 = ipaddress.ip_network("127.0.0.0/8")
LOOPBACK_V6 = ipaddress.ip_address("::1")


def _describe_port(port: dict) -> str:
    published = port.get("published", "?")
    target = port.get("target", "?")
    return f"{published}:{target}"


def _is_loopback(host_ip: object) -> bool:
    """True only for a string that parses as an address in 127.0.0.0/8 or equal to ::1."""
    if not isinstance(host_ip, str):
        return False
    try:
        address = ipaddress.ip_address(host_ip)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return address in LOOPBACK_V4
    return address == LOOPBACK_V6


def check_config(config: dict, source: str) -> list[str]:
    """Return one violation message per broken publish rule, or one if there are no services."""
    services = config.get("services") or {}
    if not services:
        return [f"{source}: no services found, so nothing was checked"]
    violations: list[str] = []
    for name, service in services.items():
        ports = service.get("ports") or []
        labels = service.get("labels") or {}
        labelled = labels.get(PUBLISH_LABEL) == PUBLISH_LABEL_VALUE
        if service.get("network_mode") == "host":
            violations.append(
                f"{source}: service {name!r} uses network_mode host; "
                "publish ports on 127.0.0.1 instead"
            )
        for port in ports:
            where = f"{source}: service {name!r} port {_describe_port(port)}"
            host_ip = port.get("host_ip")
            if not _is_loopback(host_ip):
                shown = host_ip or "missing"
                violations.append(f"{where} binds host_ip {shown}; publish on loopback only")
            if not labelled:
                violations.append(
                    f"{where} is published but the service lacks label "
                    f'{PUBLISH_LABEL}: "{PUBLISH_LABEL_VALUE}"'
                )
    return violations


def _compose_files(root: Path) -> list[Path]:
    files: set[Path] = set()
    for pattern in COMPOSE_GLOBS:
        files.update(root.glob(pattern))
    return sorted(files)


def main(argv: list[str] | None = None) -> int:
    root = REPO_ROOT
    files = _compose_files(root)
    if not files:
        print("check_publish_binds: no compose files found, nothing to check")
        return 0

    violations: list[str] = []
    for path in files:
        source = str(path.relative_to(root))
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                ".env.example",
                "-f",
                source,
                "--profile",
                "*",
                "config",
                "--format",
                "json",
            ],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
        violations.extend(check_config(json.loads(result.stdout), source))

    for violation in violations:
        print(violation, file=sys.stderr)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())

"""Repo-level gates that must stay wired into the default test run.

scripts/tests is only collected because pyproject.toml lists it in testpaths, so this
file lives in a path that is always collected and fails if that wiring, or the
publish-bind check itself, goes missing.
"""

import importlib.util
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PUBLISH_BINDS = REPO_ROOT / "scripts" / "check_publish_binds.py"


def test_pytest_collects_scripts_tests():
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    assert "scripts/tests" in config["tool"]["pytest"]["ini_options"]["testpaths"]


def _load_publish_binds():
    spec = importlib.util.spec_from_file_location("check_publish_binds", PUBLISH_BINDS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_compose(root: Path, text: str) -> None:
    (root / ".env.example").write_text("")
    (root / "deploy" / "compose").mkdir(parents=True)
    (root / "deploy" / "compose" / "app.yaml").write_text(text)


def test_publish_bind_check_rejects_wildcard_publish():
    module = _load_publish_binds()
    config = {
        "services": {
            "api": {
                "labels": {"lab.publish": "loopback"},
                "ports": [{"target": 8000, "published": "8000", "host_ip": "0.0.0.0"}],
            }
        }
    }
    assert module.check_config(config, "deploy/compose/app.yaml")


def _labelled_port_config(port: dict) -> dict:
    return {
        "services": {
            "api": {
                "labels": {"lab.publish": "loopback"},
                "ports": [{"target": 8000, "published": "8000", **port}],
            }
        }
    }


@pytest.mark.parametrize(
    "port",
    [
        {"host_ip": "192.168.1.10"},
        {"host_ip": "10.0.0.5"},
        {"host_ip": "fe80::1"},
        {"host_ip": "0:0:0:0:0:0:0:0"},
        {"host_ip": "::ffff:0.0.0.0"},
        {"host_ip": ""},
        {},
        {"host_ip": "0.0.0.0"},
        {"host_ip": "::"},
        {"host_ip": "not-an-ip"},
    ],
    ids=lambda port: repr(port.get("host_ip", "<missing>")),
)
def test_publish_bind_check_rejects_non_loopback_host_ip(port):
    violations = _load_publish_binds().check_config(
        _labelled_port_config(port), "deploy/compose/app.yaml"
    )
    assert len(violations) == 1
    assert "host_ip" in violations[0]


@pytest.mark.parametrize("host_ip", ["127.0.0.1", "127.0.0.2", "::1"])
def test_publish_bind_check_allows_loopback_host_ip(host_ip):
    config = _labelled_port_config({"host_ip": host_ip})
    assert _load_publish_binds().check_config(config, "deploy/compose/app.yaml") == []


@pytest.mark.parametrize(
    "service",
    [
        {"network_mode": "host"},
        {"network_mode": "host", "labels": {"lab.publish": "loopback"}},
    ],
    ids=["no-ports", "labelled"],
)
def test_publish_bind_check_rejects_host_networking(service):
    violations = _load_publish_binds().check_config(
        {"services": {"example": service}}, "deploy/compose/app.yaml"
    )
    assert len(violations) == 1
    assert "network_mode host" in violations[0]


@pytest.mark.parametrize("config", [{}, {"services": None}, {"services": {}}])
def test_publish_bind_check_reports_zero_services(config):
    violations = _load_publish_binds().check_config(config, "deploy/compose/app.yaml")
    assert len(violations) == 1
    assert "deploy/compose/app.yaml" in violations[0] and "no services" in violations[0]


def test_publish_bind_main_fails_when_compose_yields_zero_services(tmp_path, monkeypatch, capsys):
    module = _load_publish_binds()
    _write_compose(tmp_path, "services: {}\n")
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr=""),
    )

    assert module.main([]) == 1
    assert "no services" in capsys.readouterr().err


def test_publish_bind_main_checks_services_under_a_profile(tmp_path, monkeypatch, capsys):
    """Runs the real `docker compose config`, which only parses and needs no running stack."""
    module = _load_publish_binds()
    _write_compose(
        tmp_path,
        "name: publish-binds-test\n"
        "services:\n"
        "  web:\n"
        "    image: example/web\n"
        "    profiles: [extra]\n"
        "    labels:\n"
        '      lab.publish: "loopback"\n'
        '    ports: ["0.0.0.0:8080:80"]\n',
    )
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)

    assert module.main([]) == 1
    assert "service 'web' port 8080:80 binds host_ip 0.0.0.0" in capsys.readouterr().err


COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
SECRET_KEY_WORDS = ("PASSWORD", "SECRET", "KEY")
VARIABLE_REFERENCE = re.compile(r"\$\{[^}]+\}")


def _environment_entries(text: str) -> list[tuple[str, str]]:
    """Return (key, value) pairs from every `environment:` block in raw compose YAML.

    Handles both the map form (`KEY: value`) and the list form (`- KEY=value`).
    """
    entries = []
    block_indent = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if block_indent is not None and indent <= block_indent:
            block_indent = None
        if block_indent is None:
            if stripped == "environment:":
                block_indent = indent
            continue
        if stripped.startswith("- "):
            key, _, value = stripped[2:].partition("=")
        else:
            key, _, value = stripped.partition(":")
        entries.append((key.strip().strip("'\""), value.strip().strip("'\"")))
    return entries


def _literal_secrets(text: str) -> list[str]:
    return [
        f"{key}={value}"
        for key, value in _environment_entries(text)
        if any(word in key.upper() for word in SECRET_KEY_WORDS)
        and not VARIABLE_REFERENCE.fullmatch(value)
    ]


@pytest.mark.parametrize(
    "text",
    [
        "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: example-test-only\n",
        "services:\n  db:\n    environment:\n      - API_KEY=example\n",
        'services:\n  db:\n    environment:\n      "APP_SECRET": "x-${SUFFIX}"\n',
    ],
)
def test_literal_secret_scan_flags_literal_values(text):
    assert _literal_secrets(text)


def test_literal_secret_scan_accepts_variable_references():
    text = (
        "services:\n  db:\n    environment:\n"
        "      POSTGRES_PASSWORD: ${TEST_POSTGRES_PASSWORD:-example-test-only}\n"
        "      - API_KEY=${API_KEY:?set in .env}\n"
        "      LOG_LEVEL: debug\n"
        "    labels:\n      SECRET_LABEL: not-an-env-var\n"
    )
    assert _literal_secrets(text) == []


def test_compose_secrets_come_from_variables():
    files = sorted(p for p in COMPOSE_DIR.rglob("*") if p.suffix in (".yaml", ".yml"))
    texts = {p.relative_to(REPO_ROOT): p.read_text() for p in files}
    assert any(_environment_entries(t) for t in texts.values()), "scan found no environment keys"
    violations = {str(path): found for path, t in texts.items() if (found := _literal_secrets(t))}
    assert violations == {}


BOOTSTRAP_STATE = REPO_ROOT / "deploy" / "terraform" / "bootstrap-state.sh"
ACCOUNT_PAB_FLAGS = (
    "BlockPublicAcls",
    "IgnorePublicAcls",
    "BlockPublicPolicy",
    "RestrictPublicBuckets",
)


def test_pytest_collects_deploy_terraform_tests():
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    assert "deploy/terraform/tests" in config["tool"]["pytest"]["ini_options"]["testpaths"]


def test_bootstrap_sets_account_block_public_access_before_create_bucket():
    # Always collected, so it guards bootstrap-state.sh even if the testpaths wiring for
    # deploy/terraform/tests goes missing.
    code = "\n".join(
        "" if line.lstrip().startswith("#") else line
        for line in BOOTSTRAP_STATE.read_text().splitlines()
    )
    put = re.search(
        r"aws s3control put-public-access-block --account-id \S+"
        r" --public-access-block-configuration \\\s*\n\s*(\S+)",
        code,
    )
    assert put, "no account-level s3control put-public-access-block call"
    settings = dict(pair.split("=", 1) for pair in put.group(1).split(","))
    assert settings == {flag: "true" for flag in ACCOUNT_PAB_FLAGS}
    assert -1 < code.find("aws sts get-caller-identity") < put.start()
    read_back = code.find("aws s3control get-public-access-block")
    assert put.start() < read_back < code.find("create-bucket")


# Bash 4+ constructs that bash 3.2 (the macOS /bin/bash) rejects, mostly at runtime only,
# so `bash -n` does not catch them. `make check-bash32` and CI run the scripts under 3.2;
# this is the cheap offline guard that verify.sh runs everywhere.
BASH4_ONLY = {
    "case-conversion expansion": re.compile(r"\$\{[^}]*?(?:,,|\^\^|[A-Za-z0-9_\]](?:,|\^))\}"),
    "mapfile/readarray": re.compile(r"\b(?:mapfile|readarray)\b"),
    "associative or nameref declare": re.compile(r"\b(?:declare|local|typeset)\s+-[a-zA-Z]*[An]"),
    "|& or &>> redirection": re.compile(r"\|&|&>>"),
}


def _shell_scripts() -> list[Path]:
    tracked = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "*.sh"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return [REPO_ROOT / path for path in tracked]


def test_shell_scripts_use_no_bash4_only_constructs():
    scripts = _shell_scripts()
    assert BOOTSTRAP_STATE in scripts
    violations = []
    for path in scripts:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for name, pattern in BASH4_ONLY.items():
                if pattern.search(line):
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {name}")
    assert violations == []


@pytest.mark.parametrize(
    "line",
    [
        '[ "${value,,}" != "true" ]',
        'echo "${name^^}"',
        'x="${v,}"',
        "mapfile -t a < f",
        "declare -A m",
    ],
)
def test_bash4_guard_catches(line):
    assert any(p.search(line) for p in BASH4_ONLY.values())


@pytest.mark.parametrize(
    "line",
    ['value="${values[$i]:-missing}"', 'for i in "${!settings[@]}"; do', 'echo "${1:?usage}"'],
)
def test_bash4_guard_allows_bash32_forms(line):
    assert not any(p.search(line) for p in BASH4_ONLY.values())

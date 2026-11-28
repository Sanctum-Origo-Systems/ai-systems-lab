"""Repo-level gates that must stay wired into the default test run.

scripts/tests is only collected because pyproject.toml lists it in testpaths, so this
file lives in a path that is always collected and fails if that wiring, or the
publish-bind check itself, goes missing.
"""

import importlib.util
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

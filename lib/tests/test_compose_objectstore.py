"""The local S3 service: hardened, unpublished, and the same one the live suite proves."""

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
KEYS = ("OBJECTSTORE_ACCESS_KEY", "OBJECTSTORE_SECRET_KEY")


def compose(name: str, env_file: Path | str = ".env.example") -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in KEYS}
    return subprocess.run(
        ["docker", "compose", "--env-file", str(env_file)]
        + ["-f", f"deploy/compose/{name}", "config", "--format", "json"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def services(name: str) -> dict:
    result = compose(name)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


@pytest.fixture(scope="module")
def base() -> dict:
    return services("base.yaml")


def test_objectstore_publishes_nothing_and_stays_on_the_lab_network(base):
    assert not base["objectstore"].get("ports")
    assert set(base["objectstore"]["networks"]) == {"ai-systems-lab"}
    assert base["objectstore-init"]["network_mode"] == "none"


def test_objectstore_is_hardened(base):
    store = base["objectstore"]
    assert "@sha256:" in store["image"]
    assert store["user"] == "65532:65532"
    assert store["read_only"] is True
    assert store["cap_drop"] == ["ALL"]
    assert not store.get("cap_add")
    assert store["security_opt"] == ["no-new-privileges:true"]
    assert store.get("cpus") and store.get("mem_limit")
    assert store["healthcheck"]["test"][-1] == "http://127.0.0.1:7070/health"


def test_admin_api_is_off_the_network_and_no_ui_is_enabled(base):
    env = base["objectstore"]["environment"]
    assert env["VGW_ADMIN_PORT"] == "127.0.0.1:7071"
    assert not [name for name in env if "WEBUI" in name or "PPROF" in name]


def test_init_can_only_chown(base):
    init = base["objectstore-init"]
    assert init["entrypoint"] == ["chown", "65532:65532", "/data"]
    assert (init["cap_drop"], init["cap_add"]) == (["ALL"], ["CHOWN"])
    assert init["read_only"] is True


@pytest.mark.parametrize("missing", KEYS)
def test_compose_refuses_to_start_without_a_key(tmp_path, missing):
    lines = (REPO_ROOT / ".env.example").read_text().splitlines()
    env_file = tmp_path / "env"
    env_file.write_text("\n".join(line for line in lines if not line.startswith(missing)))
    result = compose("base.yaml", env_file)
    assert result.returncode != 0
    assert missing in result.stderr


@pytest.mark.parametrize("name", ["objectstore", "objectstore-init"])
def test_live_suite_runs_the_same_service_as_base(base, name):
    same = ("image", "user", "read_only", "cap_drop", "cap_add", "security_opt", "entrypoint")
    live = services("test-s3.yaml")[name]
    assert {k: live.get(k) for k in same} == {k: base[name].get(k) for k in same}
    vgw = [
        {k: v for k, v in (s.get("environment") or {}).items() if k.startswith("VGW_")}
        for s in (live, base[name])
    ]
    assert vgw[0] == vgw[1]


def test_live_suite_is_outside_the_default_run():
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    testpaths = config["tool"]["pytest"]["ini_options"]["testpaths"]
    live = REPO_ROOT / "lib" / "live" / "tests"
    assert list(live.glob("test_*.py"))
    assert not [p for p in testpaths if live.is_relative_to(REPO_ROOT / p)]

"""The vllm service of compose.yaml and its image: pinned, hardened and free of a model choice.

As in test_compose_serving.py, nothing here builds or runs a container. `docker compose
config` only parses, and the Dockerfile is read as text.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from lab_serving.settings import ServingSettings

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = "01-inference-serving/compose.yaml"
DOCKERFILE = REPO_ROOT / "01-inference-serving" / "services" / "vllm" / "Dockerfile"
GPU_PRESET = "deploy/env/local-gpu.env"
VLLM_IMAGE = (
    "vllm/vllm-openai@sha256:c1c9f6fd5c109ba7f0546a59f5b2f15fb87f64c77782e90a27b648b42a8e67c3"
)


def render(*env_files: Path | str, profiles: tuple[str, ...] = ("serving", "vllm")) -> dict:
    """The rendered services, with nothing from the caller's shell that could change them."""
    ours = ("OBJECTSTORE_", "LAB_", "COMPOSE_")
    flags = [arg for f in env_files for arg in ("--env-file", str(f))]
    flags += ["-f", COMPOSE_FILE, *(arg for p in profiles for arg in ("--profile", p))]
    result = subprocess.run(
        ["docker", "compose", *flags, "config", "--format", "json"],
        cwd=REPO_ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith(ours)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "variable is not set" not in result.stderr
    return json.loads(result.stdout)["services"]


def with_lines(tmp_path: Path, *lines: str) -> Path:
    env_file = tmp_path / "env"
    env_file.write_text((REPO_ROOT / ".env.example").read_text() + "\n".join(lines) + "\n")
    return env_file


@pytest.fixture(scope="module")
def services() -> dict:
    return render(GPU_PRESET, ".env.example")


@pytest.fixture(scope="module")
def vllm(services) -> dict:
    return services["vllm"]


def flag(service: dict, name: str) -> str:
    [value] = [a.split("=", 1)[1] for a in service["command"] if a.startswith(f"--{name}=")]
    return value


def mounts(service: dict) -> dict[str, dict]:
    return {volume["target"]: volume for volume in service["volumes"]}


# --- the service ----------------------------------------------------------------------------


def test_only_the_vllm_profile_starts_it(vllm):
    assert vllm["profiles"] == ["vllm"]
    assert "vllm" not in render(".env.example", profiles=("serving",))


def test_it_publishes_nothing_and_shares_only_the_lab_network(vllm):
    assert not vllm.get("ports")
    assert not vllm.get("network_mode")
    assert set(vllm["networks"]) == {"ai-systems-lab"}


def test_it_is_hardened(vllm):
    assert vllm["image"] == "ai-systems-lab/vllm:local"
    assert vllm["pull_policy"] == "never"
    assert vllm["user"] == "10001:10001"
    assert vllm["read_only"] is True
    assert vllm["cap_drop"] == ["ALL"]
    assert not vllm.get("cap_add")
    assert not vllm.get("privileged")
    assert not vllm.get("ipc")
    assert vllm["security_opt"] == ["no-new-privileges:true"]
    assert vllm["tmpfs"] == ["/tmp:uid=10001,gid=10001,mode=0700,exec"]
    assert vllm.get("cpus") and vllm.get("mem_limit")


def test_it_reserves_one_gpu_and_never_restarts_by_itself(vllm):
    assert vllm["deploy"]["resources"]["reservations"]["devices"] == [
        {"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}
    ]
    assert vllm["restart"] == "no"


def test_it_logs_like_base_yaml(services):
    assert services["vllm"]["logging"] == services["elasticmq"]["logging"]


def test_it_is_healthy_only_when_health_answers(vllm):
    command, interpreter, option, code = vllm["healthcheck"]["test"]
    assert (command, interpreter, option) == ("CMD", "python3", "-c")
    assert "urllib.request.urlopen('http://127.0.0.1:8000/health'" in code
    compile(code, "healthcheck", "exec")
    assert vllm["healthcheck"]["start_period"] == "10m0s"


def test_it_never_goes_online_for_a_model(vllm):
    assert vllm["environment"] == {"HF_HUB_OFFLINE": "1", "VLLM_NO_USAGE_STATS": "1"}


def test_every_mount_is_read_only_and_is_never_created(vllm):
    assert set(mounts(vllm)) == {"/models/model.gguf", "/models/config", "/projector.gguf"}
    for mount in vllm["volumes"]:
        assert mount["type"] == "bind"
        assert mount["read_only"] is True
        assert not mount["bind"].get("create_host_path")


def test_a_missing_path_names_its_variable(vllm):
    # Not `:?`: that would fail the other backends too, which read the same file.
    sources = {target: mount["source"] for target, mount in mounts(vllm).items()}
    assert sources == {
        "/models/model.gguf": "/set-LAB_ENGINE_WEIGHTS-in-.env",
        "/models/config": "/set-LAB_ENGINE_CONFIG_DIR-in-.env",
        "/projector.gguf": "/dev/null",
    }


def test_the_model_comes_from_the_environment(tmp_path):
    env_file = with_lines(
        tmp_path,
        "LAB_VLLM_MODEL=lab-fictional-other",
        "LAB_VLLM_MAX_MODEL_LEN=4096",
        "LAB_ENGINE_WEIGHTS=/example/weights.gguf",
        "LAB_ENGINE_CONFIG_DIR=/example/config",
        "LAB_ENGINE_PROJECTOR=/example/projector.gguf",
        "LAB_ENGINE_MAX_NUM_SEQS=3",
        "LAB_ENGINE_GPU_MEMORY_UTILIZATION=0.5",
        "LAB_ENGINE_EXTRA_ARGS=--first --second.key=/projector.gguf",
    )
    vllm = render(GPU_PRESET, env_file)["vllm"]
    assert vllm["command"] == [
        "/models/model.gguf",
        "--hf-config-path=/models/config",
        "--tokenizer=/models/config",
        "--served-model-name=lab-fictional-other",
        "--max-model-len=4096",
        "--max-num-seqs=3",
        "--gpu-memory-utilization=0.5",
        "--first",
        "--second.key=/projector.gguf",
    ]
    assert {target: mount["source"] for target, mount in mounts(vllm).items()} == {
        "/models/model.gguf": "/example/weights.gguf",
        "/models/config": "/example/config",
        "/projector.gguf": "/example/projector.gguf",
    }


@pytest.mark.parametrize("name", ["admission", "worker"])
def test_the_services_ask_for_the_model_and_context_that_vllm_serves(services, vllm, name):
    environment = services[name]["environment"]
    assert environment["LAB_VLLM_BASE_URL"] == "http://vllm:8000"
    assert environment["LAB_VLLM_MODEL"] == flag(vllm, "served-model-name")
    assert environment["LAB_VLLM_MAX_MODEL_LEN"] == flag(vllm, "max-model-len")


def test_the_preset_lets_vllms_own_queue_fill(services, vllm):
    """Or engine_metrics never sees a waiting request, and never rejects one."""
    slots = int(services["admission"]["environment"]["LAB_DISPATCH_CONCURRENCY"])
    max_waiting = ServingSettings.model_fields["admission_max_waiting"].default
    assert slots >= int(flag(vllm, "max-num-seqs")) + max_waiting


# --- Dockerfile -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def instructions() -> list[str]:
    """The Dockerfile's instructions, one per line, without comments."""
    text = re.sub(r"^\s*#.*\n", "", DOCKERFILE.read_text(), flags=re.M).replace("\\\n", " ")
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def test_both_stages_start_from_the_pinned_vllm(instructions):
    assert instructions[0] == f"ARG VLLM_IMAGE={VLLM_IMAGE}"
    assert [line for line in instructions if line.startswith("FROM ")] == [
        "FROM ${VLLM_IMAGE} AS build",
        "FROM ${VLLM_IMAGE}",
    ]


def test_every_download_is_pinned_and_checked(instructions):
    downloads = [line.split() for line in instructions if line.startswith("ADD ")]
    assert len(downloads) == 2
    [check] = [line for line in instructions if "sha256sum" in line]
    assert "| sha256sum --check --strict &&" in check
    for _, url, path in downloads:
        assert url.startswith("https://")
        assert re.search(rf'"[0-9a-f]{{64}} {re.escape(path)}"', check)
    assert re.search(r"/vllm-gguf-plugin/tar\.gz/[0-9a-f]{40}$", downloads[0][1])
    installs = " ".join(line for line in instructions if "uv pip install" in line)
    assert re.findall(r'"([a-z]+)==[\d.]+"', installs) == ["setuptools", "wheel"]


def test_the_final_stage_installs_offline_and_drops_root(instructions):
    assert instructions[instructions.index("FROM ${VLLM_IMAGE}") + 1 :] == [
        "COPY --from=build /wheels/ /wheels/",
        "RUN uv pip install --system --break-system-packages --no-deps --no-index /wheels/*.whl",
        "ENV HOME=/tmp",
        "USER 10001:10001",
    ]


def test_dockerfile_needs_no_buildkit():
    text = DOCKERFILE.read_text()
    assert "--mount" not in text
    assert "--checksum" not in text
    assert "<<" not in text
    assert not re.search(r"^#\s*syntax\s*=", text, re.M)

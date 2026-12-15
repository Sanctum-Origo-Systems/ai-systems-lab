"""The vllm service of compose.yaml, its preset and the model it serves: pinned and hardened.

As in test_compose_serving.py, nothing here runs a container. `docker compose config` only
parses.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from lab_serving.bench import experiments
from lab_serving.settings import ServingSettings

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = "01-inference-serving/compose.yaml"
MODEL_FILES = REPO_ROOT / "01-inference-serving" / "services" / "vllm" / "qwen3.5-9b.sha256"
README = REPO_ROOT / "01-inference-serving" / "README.md"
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
    assert vllm["image"] == VLLM_IMAGE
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
    assert vllm["environment"] == {
        "HF_HUB_OFFLINE": "1",
        "HOME": "/tmp",
        "VLLM_NO_USAGE_STATS": "1",
    }


def test_the_model_is_one_read_only_mount_that_is_never_created(vllm):
    # Not `:?` for a missing path: that would fail the other backends too.
    [(target, mount)] = mounts(vllm).items()
    assert (target, mount["source"]) == ("/models/model", "/set-LAB_ENGINE_MODEL_DIR-in-.env")
    assert mount["type"] == "bind"
    assert mount["read_only"] is True
    assert not mount["bind"].get("create_host_path")


def test_the_preset_serves_text_without_thinking_at_the_measured_limits(vllm):
    assert vllm["command"] == [
        "/models/model",
        "--served-model-name=qwen3.5-9b",
        "--language-model-only",
        "--default-chat-template-kwargs.enable_thinking=false",
        "--max-model-len=8192",
        "--max-num-seqs=16",
        "--max-num-batched-tokens=2048",
        "--gpu-memory-utilization=0.92",
    ]


def test_every_limit_can_be_changed_in_the_environment(tmp_path):
    env_file = with_lines(
        tmp_path,
        "LAB_VLLM_MODEL=lab-fictional-other",
        "LAB_VLLM_MAX_MODEL_LEN=4096",
        "LAB_ENGINE_MODEL_DIR=/example/model",
        "LAB_ENGINE_MAX_NUM_SEQS=3",
        "LAB_ENGINE_MAX_NUM_BATCHED_TOKENS=512",
        "LAB_ENGINE_GPU_MEMORY_UTILIZATION=0.5",
        "LAB_ENGINE_EXTRA_ARGS=--first --second.key=value",
    )
    vllm = render(GPU_PRESET, env_file)["vllm"]
    assert [flag(vllm, name) for name in ("served-model-name", "max-model-len")] == [
        "lab-fictional-other",
        "4096",
    ]
    assert flag(vllm, "max-num-seqs") == "3"
    assert flag(vllm, "max-num-batched-tokens") == "512"
    assert flag(vllm, "gpu-memory-utilization") == "0.5"
    # Last, so they can override the arguments above.
    assert vllm["command"][-2:] == ["--first", "--second.key=value"]
    assert mounts(vllm)["/models/model"]["source"] == "/example/model"


@pytest.mark.parametrize("name", ["admission", "worker"])
def test_the_services_ask_for_the_model_and_context_that_vllm_serves(services, vllm, name):
    environment = services[name]["environment"]
    assert environment["LAB_VLLM_BASE_URL"] == "http://vllm:8000"
    assert environment["LAB_VLLM_MODEL"] == flag(vllm, "served-model-name")
    assert environment["LAB_VLLM_MAX_MODEL_LEN"] == flag(vllm, "max-model-len")


def test_admission_reads_the_number_of_requests_that_vllm_runs(services, vllm, tmp_path):
    """engine_metrics admits what vLLM runs plus the waiting limit, so both read one value."""
    environment = services["admission"]["environment"]
    assert environment["LAB_ENGINE_MAX_NUM_SEQS"] == flag(vllm, "max-num-seqs") == "16"
    changed = render(GPU_PRESET, with_lines(tmp_path, "LAB_ENGINE_MAX_NUM_SEQS=3"))
    assert changed["admission"]["environment"]["LAB_ENGINE_MAX_NUM_SEQS"] == "3"
    assert flag(changed["vllm"], "max-num-seqs") == "3"


def test_the_preset_lets_vllms_own_queue_fill(services, vllm):
    """Or engine_metrics never sees a waiting request, and never rejects one."""
    slots = int(services["admission"]["environment"]["LAB_DISPATCH_CONCURRENCY"])
    max_waiting = ServingSettings.model_fields["admission_max_waiting"].default
    assert slots >= int(flag(vllm, "max-num-seqs")) + max_waiting


def test_the_admission_cap_is_what_vllm_runs_plus_a_few_waiting(services, vllm):
    """A cap far above it queues in vLLM, and one below it leaves the GPU idle (RESULTS.md)."""
    cap = int(services["admission"]["environment"]["LAB_TOKEN_BUDGET_CONCURRENCY"])
    max_waiting = ServingSettings.model_fields["admission_max_waiting"].default
    assert cap == int(flag(vllm, "max-num-seqs")) + max_waiting == experiments.CAP


def test_the_token_budget_is_what_was_measured_to_fit_the_cache(services, vllm):
    budget = int(services["admission"]["environment"]["LAB_TOKEN_BUDGET_TOKENS"])
    assert budget == int(flag(vllm, "max-num-seqs")) * 2048


def test_the_experiments_start_from_the_preset(vllm):
    assert flag(vllm, "max-num-seqs") == experiments.ENGINE["max_num_seqs"]
    assert flag(vllm, "max-num-batched-tokens") == experiments.ENGINE["max_num_batched_tokens"]


# --- the model ------------------------------------------------------------------------------


def test_the_readme_names_the_pinned_model():
    [source] = re.findall(r"^# source: (\S+)$", MODEL_FILES.read_text(), re.M)
    repository, revision = source.split("/resolve/")
    assert repository == "https://huggingface.co/Qwen/Qwen3.5-9B"
    assert re.fullmatch(r"[0-9a-f]{40}", revision)
    assert revision in README.read_text()


def test_the_model_is_complete():
    """Weights, config, tokenizer and chat template. Without the last, thinking stays on."""
    names = {line.split()[1] for line in MODEL_FILES.read_text().splitlines() if line[0] != "#"}
    shards = {f"model.safetensors-0000{n}-of-00004.safetensors" for n in range(1, 5)}
    others = {"config.json", "tokenizer.json", "chat_template.jinja"}
    assert shards | {"model.safetensors.index.json"} | others <= names

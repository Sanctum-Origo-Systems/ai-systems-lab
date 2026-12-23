"""The 01 services in containers: one pinned image, hardened, published on loopback only.

The compose checks read the normalized JSON from `docker compose config`, which only parses.
The Dockerfile, .dockerignore and elasticmq.conf are read as text. Nothing here builds or
runs a container.
"""

import inspect
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from lab_serving.settings import ServingSettings
from lab_serving.worker.worker import Worker
from labkit.settings import load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = "01-inference-serving/compose.yaml"
DOCKERFILE = REPO_ROOT / "01-inference-serving" / "services" / "serving" / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
ELASTICMQ_CONF = REPO_ROOT / "deploy" / "compose" / "elasticmq" / "elasticmq.conf"
DATA_VARIABLES = REPO_ROOT / "deploy" / "terraform" / "01-data" / "variables.tf"

KEYS = ("OBJECTSTORE_ACCESS_KEY", "OBJECTSTORE_SECRET_KEY")
SERVICES = ("admission", "worker", "autoscaler")
HEALTH_PORTS = {"admission": 8080, "worker": 9100, "autoscaler": 9100}
IMAGE = "ai-systems-lab/serving:local"

PYTHON_IMAGE = (
    "python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
)
UV_IMAGE = (
    "ghcr.io/astral-sh/uv:0.13.10"
    "@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f"
)


# What the three services get from the preset and .env, and only when it is set there.
PASSED_ON = {
    "LAB_VLLM_BASE_URL": "http://vllm.example.invalid:8000",
    "LAB_VLLM_MODEL": "lab-fictional-chat",
    "LAB_VLLM_MAX_MODEL_LEN": "4096",
    "LAB_BEDROCK_MODEL_ID": "example.other-model-v1:0",
    "LAB_BEDROCK_MAX_CONTEXT_TOKENS": "2048",
    "LAB_AWS_REGION": "eu-west-1",
    "LAB_ADMISSION_POLICY": "off",
    "LAB_ADMISSION_MAX_WAITING": "7",
    "LAB_ADMISSION_MAX_KV_USAGE": "0.5",
    "LAB_ENGINE_MAX_NUM_SEQS": "6",
    "LAB_TOKEN_BUDGET_TOKENS": "1000",
    "LAB_TOKEN_BUDGET_CONCURRENCY": "5",
    "LAB_DISPATCH_CONCURRENCY": "3",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.example.invalid:4318",
    "OTEL_TRACES_SAMPLER": "parentbased_traceidratio",
    "OTEL_TRACES_SAMPLER_ARG": "0.25",
}
PRESETS = [f"deploy/env/local-{name}.env" for name in ("fake", "gpu", "ec2")]


def render(*env_files: Path | str, **env: str) -> subprocess.CompletedProcess[str]:
    """Render the file, with nothing from the caller's shell that could change the result."""
    ours = (*KEYS, "LAB_", "COMPOSE_", "OTEL_")
    clean = {k: v for k, v in os.environ.items() if not k.startswith(ours)}
    flags = [arg for f in env_files or (".env.example",) for arg in ("--env-file", str(f))]
    return subprocess.run(
        ["docker", "compose", *flags, "-f", COMPOSE_FILE]
        + ["--profile", "serving", "config", "--format", "json"],
        cwd=REPO_ROOT,
        env=clean | env,
        capture_output=True,
        text=True,
        check=False,
    )


def rendered(*env_files: Path | str, **env: str) -> dict:
    result = render(*env_files, **env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def container_environment(service: dict) -> dict[str, str]:
    """What the container gets. Compose renders a key that has no value as null and drops it."""
    return {k: v for k, v in service["environment"].items() if v is not None}


def variables(env_file: str) -> dict[str, str]:
    lines = (REPO_ROOT / env_file).read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


@pytest.fixture(scope="module")
def config() -> dict:
    return rendered()


@pytest.fixture(scope="module")
def services(config) -> dict:
    return config["services"]


# --- compose.yaml ---------------------------------------------------------------------------


def test_the_serving_profile_has_exactly_the_four_services(config, services):
    assert config["name"] == "ai-systems-lab"
    in_profile = {name for name, s in services.items() if "serving" in (s.get("profiles") or [])}
    assert in_profile == {*SERVICES, "results-init"}
    assert {"elasticmq", "objectstore"} <= set(services), "base.yaml is not included"


def test_only_admission_publishes_and_only_on_loopback(services):
    assert [name for name, s in services.items() if s.get("ports")] == ["admission"]
    [port] = services["admission"]["ports"]
    assert (port["host_ip"], str(port["published"]), port["target"]) == ("127.0.0.1", "8080", 8080)
    assert services["admission"]["labels"] == {"lab.publish": "loopback"}


@pytest.mark.parametrize("name", SERVICES)
def test_service_runs_its_module_from_the_one_local_image(services, name):
    assert services[name]["image"] == IMAGE
    assert services[name]["pull_policy"] == "never"
    assert services[name]["command"] == ["python", "-m", f"lab_serving.{name}"]
    assert not services[name].get("entrypoint")


@pytest.mark.parametrize("name", SERVICES)
def test_service_is_hardened(services, name):
    service = services[name]
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert not service.get("cap_add")
    assert not service.get("privileged")
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["user"] == "10001:10001"
    assert service["tmpfs"] == ["/tmp:uid=10001,gid=10001,mode=0700"]
    assert not service.get("volumes")
    assert service.get("cpus") and service.get("mem_limit")
    assert set(service["networks"]) == {"ai-systems-lab"}


@pytest.mark.parametrize("name", [*SERVICES, "results-init"])
def test_service_logs_like_base_yaml(services, name):
    assert services[name]["logging"]["driver"] == "gelf"
    assert services[name]["logging"] == services["elasticmq"]["logging"]


@pytest.mark.parametrize("name", SERVICES)
def test_healthcheck_asks_healthz_with_python(services, name):
    command, interpreter, flag, code = services[name]["healthcheck"]["test"]
    assert (command, interpreter, flag) == ("CMD", "python", "-c")
    assert "urllib.request.urlopen(" in code
    assert f"'http://127.0.0.1:{HEALTH_PORTS[name]}/healthz'" in code
    compile(code, "healthcheck", "exec")


@pytest.mark.parametrize("name", SERVICES)
def test_environment_is_exactly_the_documented_one(services, name):
    # No preset here, so none of PASSED_ON has a value.
    assert container_environment(services[name]) == {
        "LAB_SERVICE_NAME": name,
        "LAB_HTTP_HOST": "0.0.0.0",
        "LAB_METRICS_BIND": "0.0.0.0",
        "LAB_INFERENCE_BACKEND": "fake",
        "LAB_QUEUE_BACKEND": "sqs",
        "LAB_JOB_QUEUE_URL": "http://elasticmq:9324/000000000000/lab-jobs",
        "QUEUE_ENDPOINT": "http://elasticmq:9324",
        "LAB_OBJECT_STORE_BACKEND": "s3",
        "LAB_RESULTS_BUCKET": "lab-results",
        "S3_ENDPOINT": "http://objectstore:7070",
        "AWS_ACCESS_KEY_ID": "example-not-a-secret",
        "AWS_SECRET_ACCESS_KEY": "example-not-a-secret",
    }


def test_keys_and_backend_come_from_the_environment(tmp_path):
    env_file = tmp_path / "env"
    env_file.write_text(
        "POSTGRES_PASSWORD=example\n"
        "OBJECTSTORE_ACCESS_KEY=example-access\n"
        "OBJECTSTORE_SECRET_KEY=example-secret\n"
    )
    services = rendered(env_file, LAB_INFERENCE_BACKEND="vllm")["services"]
    for name in SERVICES:
        environment = services[name]["environment"]
        assert environment["AWS_ACCESS_KEY_ID"] == "example-access"
        assert environment["AWS_SECRET_ACCESS_KEY"] == "example-secret"
        assert environment["LAB_INFERENCE_BACKEND"] == "vllm"


@pytest.mark.parametrize("preset", PRESETS)
def test_preset_reaches_the_three_services_and_loads(monkeypatch, preset):
    # LAB_ENGINE_* are for the vllm container, see test_compose_vllm.py.
    expected = {k: v for k, v in variables(preset).items() if not k.startswith("LAB_ENGINE_")}
    assert expected["LAB_INFERENCE_BACKEND"]
    services = rendered(preset, ".env.example")["services"]
    for name in SERVICES:
        environment = container_environment(services[name])
        assert expected.items() <= environment.items()
        with monkeypatch.context() as patch:
            for variable in [v for v in os.environ if v.startswith("LAB_")]:
                patch.delenv(variable)
            for variable, value in environment.items():
                patch.setenv(variable, value)
            settings = load_settings(ServingSettings)
        assert settings.service_name == name
        assert settings.inference_backend == expected["LAB_INFERENCE_BACKEND"]


def test_the_last_env_file_wins_and_every_variable_is_passed_on(tmp_path):
    env_file = tmp_path / "env"
    overrides = "".join(f"{k}={v}\n" for k, v in PASSED_ON.items())
    env_file.write_text((REPO_ROOT / ".env.example").read_text() + overrides)
    preset = "deploy/env/local-gpu.env"
    assert variables(preset)["LAB_VLLM_BASE_URL"] != PASSED_ON["LAB_VLLM_BASE_URL"]
    services = rendered(preset, env_file)["services"]
    for name in SERVICES:
        assert PASSED_ON.items() <= services[name]["environment"].items()
        assert services[name]["environment"]["LAB_INFERENCE_BACKEND"] == "vllm"


@pytest.mark.parametrize("name", SERVICES)
def test_without_a_preset_no_passed_on_variable_has_a_value(services, name):
    assert not PASSED_ON.keys() & container_environment(services[name]).keys()


@pytest.mark.parametrize("missing", KEYS)
def test_rendering_fails_without_a_key(tmp_path, missing):
    lines = (REPO_ROOT / ".env.example").read_text().splitlines()
    env_file = tmp_path / "env"
    env_file.write_text("\n".join(line for line in lines if not line.startswith(missing)))
    result = render(env_file)
    assert result.returncode != 0
    assert missing in result.stderr


@pytest.mark.parametrize("name", SERVICES)
def test_service_waits_for_the_queue_and_the_bucket(services, name):
    conditions = {dep: d["condition"] for dep, d in services[name]["depends_on"].items()}
    assert conditions == {
        "elasticmq": "service_healthy",
        "results-init": "service_completed_successfully",
    }


def test_results_init_creates_the_bucket_the_services_use(services):
    init, store = services["results-init"], services["objectstore"]
    bucket = services["admission"]["environment"]["LAB_RESULTS_BUCKET"]
    root = store["environment"]["VGW_BACKEND_ARG"]
    assert init["entrypoint"] == ["mkdir", "-p", f"{root}/{bucket}"]
    assert not init.get("command")
    [mount] = init["volumes"]
    assert (mount["type"], mount["source"], mount["target"]) == ("volume", "s3data", root)
    assert "s3data" in [volume["source"] for volume in store["volumes"]]


def test_results_init_is_hardened_and_waits_for_the_object_store(services):
    init = services["results-init"]
    assert init["image"] == services["objectstore"]["image"]
    assert init["user"] == services["objectstore"]["user"] == "65532:65532"
    assert init["network_mode"] == "none"
    assert init["read_only"] is True
    assert init["cap_drop"] == ["ALL"]
    assert not init.get("cap_add")
    assert init["security_opt"] == ["no-new-privileges:true"]
    assert {dep: d["condition"] for dep, d in init["depends_on"].items()} == {
        "objectstore": "service_healthy"
    }


# --- elasticmq.conf -------------------------------------------------------------------------


def _body(text: str, name: str) -> str:
    """The text between the braces of the block called `name`."""
    header = re.search(rf"(?<![\w-]){re.escape(name)}\s*\{{", text)
    assert header, f"no block {name!r}"
    depth = 1
    for i in range(header.end(), len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[header.end() : i]
    raise AssertionError(f"unterminated block {name!r}")


@pytest.fixture(scope="module")
def elasticmq_conf() -> str:
    """The file without its comments, so prose never satisfies an assertion."""
    return re.sub(r"^\s*#.*$", "", ELASTICMQ_CONF.read_text(), flags=re.M)


def test_the_job_queue_is_defined_in_elasticmq_conf(services, elasticmq_conf):
    assert elasticmq_conf.strip().startswith('include classpath("application.conf")')
    queue = services["worker"]["environment"]["LAB_JOB_QUEUE_URL"].rsplit("/", 1)[-1]
    queues = _body(elasticmq_conf, "queues")
    dead_letters = _body(_body(queues, queue), "deadLettersQueue")
    dlq = re.search(r'name\s*=\s*"([^"]+)"', dead_letters)
    assert dlq and dlq.group(1) == f"{queue}-dlq"
    assert _body(queues, dlq.group(1)).strip() == ""


def test_queue_limits_match_the_worker_and_terraform(elasticmq_conf):
    queue = _body(elasticmq_conf, "lab-jobs")
    count = re.search(r"maxReceiveCount\s*=\s*(\d+)", queue)
    visibility = re.search(r"defaultVisibilityTimeout\s*=\s*(\d+) seconds", queue)
    in_terraform = re.search(
        r"default\s*=\s*(\d+)", _body(DATA_VARIABLES.read_text(), 'variable "max_receive_count"')
    )
    assert count and visibility and in_terraform
    worker = inspect.signature(Worker).parameters
    assert int(count.group(1)) == int(in_terraform.group(1)) == worker["max_attempts"].default == 3
    assert int(visibility.group(1)) == worker["visibility_s"].default == 30


def test_elasticmq_mounts_the_file_read_only(services):
    [mount] = services["elasticmq"]["volumes"]
    assert mount["type"] == "bind"
    assert mount["source"] == str(ELASTICMQ_CONF)
    assert mount["target"] == "/opt/elasticmq.conf"
    assert mount["read_only"] is True


# --- Dockerfile -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stages() -> list[list[str]]:
    """The Dockerfile's instructions, one list per stage, without comments."""
    text = DOCKERFILE.read_text().replace("\\\n", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    stages: list[list[str]] = []
    for line in lines:
        if not line or line.startswith("#"):
            continue
        if line.startswith("FROM "):
            stages.append([])
        stages[-1].append(line)
    return stages


def test_both_stages_start_from_the_pinned_python(stages):
    assert [stage[0] for stage in stages] == [
        f"FROM {PYTHON_IMAGE} AS build",
        f"FROM {PYTHON_IMAGE}",
    ]


def test_build_stage_installs_the_locked_package_with_the_pinned_uv(stages):
    build = stages[0]
    assert [line for line in build if line.startswith(f"COPY --from={UV_IMAGE} /uv ")]
    assert "ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never" in build
    assert "WORKDIR /app" in build
    assert [line for line in build if line.startswith("RUN ")] == [
        "RUN uv sync --locked --package lab-serving --no-dev --no-editable"
    ]


def test_build_stage_has_the_metadata_of_every_workspace_member(stages):
    """`uv sync --locked` fails when a member's pyproject.toml is missing from the context."""
    copies = [line.split()[1:] for line in stages[0] if re.match(r"COPY (?!--)", line)]
    assert copies == [
        ["pyproject.toml", "uv.lock", "./"],
        ["lib/", "lib/"],
        ["01-inference-serving/", "01-inference-serving/"],
        ["02-evals/pyproject.toml", "02-evals/"],
    ]
    root = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    for member in root["tool"]["uv"]["workspace"]["members"]:
        assert [f"{member}/", f"{member}/"] in copies or [
            f"{member}/pyproject.toml",
            f"{member}/",
        ] in copies, f"{member}/pyproject.toml isn't copied into the build stage"


def test_final_stage_is_only_the_virtual_environment(stages):
    assert stages[-1][1:] == [
        "COPY --from=build /app/.venv /app/.venv",
        'ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1',
        "VOLUME /tmp",
        "USER 10001:10001",
    ]


def test_dockerfile_needs_no_buildkit():
    text = DOCKERFILE.read_text()
    assert "--mount" not in text
    assert "<<" not in text
    assert not re.search(r"^#\s*syntax\s*=", text, re.M)
    assert not DOCKERFILE.with_name("Dockerfile.dockerignore").exists()


# --- .dockerignore --------------------------------------------------------------------------

ALLOWED = [
    "pyproject.toml",
    "uv.lock",
    "lib/pyproject.toml",
    "lib/README.md",
    "lib/src",
    "01-inference-serving/pyproject.toml",
    "01-inference-serving/README.md",
    "01-inference-serving/src",
    "02-evals/pyproject.toml",
]


def _patterns() -> list[str]:
    lines = [line.strip() for line in DOCKERIGNORE.read_text().splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def _matches(pattern: str, path: str) -> bool:
    """Docker's rule: a pattern matches a path, or any parent directory of it."""
    regex = ""
    for token in re.findall(r"\*\*/|\*\*|\*|[^*]+", pattern):
        regex += {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}.get(token) or re.escape(token)
    parts = path.split("/")
    return any(re.fullmatch(regex, "/".join(parts[:n])) for n in range(1, len(parts) + 1))


def _ignored(path: str) -> bool:
    """Whether Docker keeps `path` out of the build context. The last match wins."""
    ignored = False
    for pattern in _patterns():
        if _matches(pattern.removeprefix("!"), path):
            ignored = not pattern.startswith("!")
    return ignored


def test_dockerignore_ignores_everything_then_allows_only_the_build_inputs():
    patterns = _patterns()
    assert patterns[0] == "*"
    assert [p.removeprefix("!") for p in patterns if p.startswith("!")] == ALLOWED


@pytest.mark.parametrize("directory", ["", "lib/", "lib/src/labkit/", "01-inference-serving/src/"])
@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", ".git", ".git/config", "doc/notes.md", "a.tfvars", "a.tfvars.json"],
)
def test_dockerignore_keeps_private_files_out(directory, name):
    assert _ignored(directory + name)


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "deploy/terraform/base/terraform.tfvars",
        "lib/tests/test_smoke.py",
        "01-inference-serving/compose.yaml",
        "01-inference-serving/tests/test_smoke.py",
        "01-inference-serving/src/lab_serving/__pycache__/settings.cpython-313.pyc",
        "02-evals/README.md",
        "02-evals/src/lab_evals/__main__.py",
    ],
)
def test_dockerignore_keeps_out_what_the_build_does_not_need(path):
    assert _ignored(path)


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        "lib/pyproject.toml",
        "lib/src/labkit/settings.py",
        "01-inference-serving/pyproject.toml",
        "01-inference-serving/src/lab_serving/admission/__main__.py",
        "02-evals/pyproject.toml",
    ],
)
def test_dockerignore_lets_the_build_inputs_through(path):
    assert (REPO_ROOT / path).is_file()
    assert not _ignored(path)

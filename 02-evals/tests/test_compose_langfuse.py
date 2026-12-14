"""The optional Langfuse stack: pinned, hardened, on loopback only and apart from stage 01.

The checks read the normalized JSON from `docker compose config`, which only parses. Nothing
here starts a container.
"""

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = "02-evals/compose.yaml"
STAGE_01_FILE = "01-inference-serving/compose.yaml"

SECRETS = (
    "LANGFUSE_DB_PASSWORD",
    "LANGFUSE_CLICKHOUSE_PASSWORD",
    "LANGFUSE_REDIS_PASSWORD",
    "LANGFUSE_S3_ACCESS_KEY",
    "LANGFUSE_S3_SECRET_KEY",
    "LANGFUSE_SALT",
    "LANGFUSE_ENCRYPTION_KEY",
    "LANGFUSE_NEXTAUTH_SECRET",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_USER_EMAIL",
    "LANGFUSE_USER_PASSWORD",
)
# A different value for each, so a test sees which one ended up where.
VALUES = {name: f"example-{name.lower().replace('_', '-')}" for name in SECRETS}

LANGFUSE = ("langfuse-web", "langfuse-worker")
HELPERS = ("filestore-init", "bucket-init")
STORES = ("postgres", "clickhouse", "redis", "filestore")
SERVICES = (*LANGFUSE, *STORES, *HELPERS)

IMAGES = {
    "langfuse-web": "langfuse/langfuse:4.97.0"
    "@sha256:ed03010e8828b168dea6d14bad61550053f6ed7f60cf5e8e6bed87346bb20e9e",
    "langfuse-worker": "langfuse/langfuse-worker:4.97.0"
    "@sha256:4082c3b1e6af8b90c26cadf6315bab8d175fec28eb02b2240f86627a1eab968c",
    "clickhouse": "clickhouse/clickhouse-server:26.3.62.3"
    "@sha256:de3e47c64078aa196dae2349e048fc98ba81947f651f5c20e06e46baea8ae40a",
    "redis": "redis:7-alpine"
    "@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe",
}
# Service here -> the service of stage 01 (with base.yaml) whose image it shares.
SAME_IMAGE = {
    "postgres": "postgres",
    "filestore": "objectstore",
    "filestore-init": "objectstore-init",
    "bucket-init": "results-init",
}
MEMORY_MB = {
    "langfuse-web": 2048,
    "langfuse-worker": 2048,
    "postgres": 1024,
    "clickhouse": 4096,
    "redis": 512,
    "filestore": 512,
    "filestore-init": 64,
    "bucket-init": 64,
}
HEALTHCHECKS = {
    "langfuse-web": "CMD wget -q -O /dev/null http://127.0.0.1:3000/api/public/ready",
    "langfuse-worker": "CMD wget -q -O /dev/null http://127.0.0.1:3030/api/health",
    "postgres": "CMD-SHELL pg_isready -h 127.0.0.1 -U postgres -d langfuse",
    "clickhouse": "CMD wget -q -O /dev/null http://127.0.0.1:8123/ping",
    "redis": "CMD redis-cli -e ping",
    "filestore": "CMD wget -q -O /dev/null http://127.0.0.1:7070/health",
}

SHARED_ENVIRONMENT = {
    "DATABASE_URL": "postgresql://postgres:example-langfuse-db-password@postgres:5432/langfuse",
    "SALT": "example-langfuse-salt",
    "ENCRYPTION_KEY": "example-langfuse-encryption-key",
    "NEXTAUTH_URL": "http://127.0.0.1:3001",
    "TELEMETRY_ENABLED": "false",
    "CLICKHOUSE_URL": "http://clickhouse:8123",
    "CLICKHOUSE_MIGRATION_URL": "clickhouse://clickhouse:9000",
    "CLICKHOUSE_USER": "clickhouse",
    "CLICKHOUSE_PASSWORD": "example-langfuse-clickhouse-password",
    "CLICKHOUSE_CLUSTER_ENABLED": "false",
    "REDIS_HOST": "redis",
    "REDIS_PORT": "6379",
    "REDIS_AUTH": "example-langfuse-redis-password",
} | {
    f"LANGFUSE_S3_{kind}_UPLOAD_{name}": value
    for kind, prefix in (("EVENT", "events/"), ("MEDIA", "media/"))
    for name, value in {
        "BUCKET": "langfuse",
        "REGION": "us-east-1",
        "ENDPOINT": "http://filestore:7070",
        "ACCESS_KEY_ID": "example-langfuse-s3-access-key",
        "SECRET_ACCESS_KEY": "example-langfuse-s3-secret-key",
        "FORCE_PATH_STYLE": "true",
        "PREFIX": prefix,
    }.items()
}
WEB_ENVIRONMENT = {
    "NEXTAUTH_SECRET": "example-langfuse-nextauth-secret",
    "HOSTNAME": "0.0.0.0",
    "AUTH_DISABLE_SIGNUP": "true",
    "LANGFUSE_INIT_ORG_ID": "lab-evals",
    "LANGFUSE_INIT_ORG_NAME": "lab-evals",
    "LANGFUSE_INIT_PROJECT_ID": "lab-evals",
    "LANGFUSE_INIT_PROJECT_NAME": "lab-evals",
    "LANGFUSE_INIT_PROJECT_PUBLIC_KEY": "example-langfuse-public-key",
    "LANGFUSE_INIT_PROJECT_SECRET_KEY": "example-langfuse-secret-key",
    "LANGFUSE_INIT_USER_EMAIL": "example-langfuse-user-email",
    "LANGFUSE_INIT_USER_NAME": "lab",
    "LANGFUSE_INIT_USER_PASSWORD": "example-langfuse-user-password",
}


def render(
    env_file: Path | str = ".env.example", file: str = COMPOSE_FILE
) -> subprocess.CompletedProcess[str]:
    """Render a file, with nothing from the caller's shell that could change the result."""
    ours = ("LANGFUSE_", "LAB_", "COMPOSE_", "OBJECTSTORE_", "POSTGRES_")
    return subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), "-f", file]
        + ["--profile", "*", "config", "--format", "json"],
        cwd=REPO_ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith(ours)},
        capture_output=True,
        text=True,
        check=False,
    )


def rendered(env_file: Path | str = ".env.example", file: str = COMPOSE_FILE) -> dict:
    result = render(env_file, file)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def write_env(path: Path, values: dict[str, str]) -> Path:
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    return path


@pytest.fixture(scope="module")
def config() -> dict:
    return rendered()


@pytest.fixture(scope="module")
def services(config) -> dict:
    return config["services"]


@pytest.fixture(scope="module")
def stage_01() -> dict:
    """Stage 01 with everything it includes from base.yaml."""
    return rendered(file=STAGE_01_FILE)


@pytest.fixture(scope="module")
def distinct(tmp_path_factory) -> dict:
    """The services, rendered with a different value for each secret."""
    env_file = write_env(tmp_path_factory.mktemp("env") / "env", VALUES)
    return rendered(env_file)["services"]


@pytest.fixture(scope="module")
def example() -> dict[str, str]:
    lines = (REPO_ROOT / ".env.example").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


# --- apart from stage 01 --------------------------------------------------------------------


def test_stack_is_the_documented_one_and_starts_without_a_profile(config, services):
    assert config["name"] == "ai-systems-lab-evals"
    assert set(services) == set(SERVICES)
    assert not [name for name, s in services.items() if s.get("profiles")]


def test_nothing_is_shared_with_stage_01(config, stage_01):
    assert config["name"] != stage_01["name"]
    assert set(config["networks"]) == {"evals"}
    assert set(config["volumes"]) == {"postgres", "clickhouse", "redis", "filestore"}
    for kind in ("networks", "volumes"):
        assert not [key for key, item in config[kind].items() if item.get("external")]
        ours = {item["name"] for item in config[kind].values()}
        assert not ours & {item["name"] for item in stage_01[kind].values()}


@pytest.mark.parametrize("name", SERVICES)
def test_service_is_on_the_evals_network_or_on_none(services, name):
    if name in HELPERS:
        assert services[name]["network_mode"] == "none"
    else:
        assert "network_mode" not in services[name]
        assert set(services[name]["networks"]) == {"evals"}


@pytest.mark.parametrize(
    ("name", "volume", "target"),
    [
        ("postgres", "postgres", "/var/lib/postgresql/data"),
        ("clickhouse", "clickhouse", "/var/lib/clickhouse"),
        ("redis", "redis", "/data"),
        ("filestore", "filestore", "/data"),
        ("filestore-init", "filestore", "/data"),
        ("bucket-init", "filestore", "/data"),
    ],
)
def test_service_mounts_only_its_named_volume(services, name, volume, target):
    [mount] = services[name]["volumes"]
    assert (mount["type"], mount["source"], mount["target"]) == ("volume", volume, target)


# --- ports ----------------------------------------------------------------------------------


def test_only_the_web_service_publishes_and_only_on_loopback(services):
    assert [name for name, s in services.items() if s.get("ports")] == ["langfuse-web"]
    [port] = services["langfuse-web"]["ports"]
    assert (port["host_ip"], str(port["published"]), port["target"]) == ("127.0.0.1", "3001", 3000)
    assert services["langfuse-web"]["labels"] == {"lab.publish": "loopback"}


def test_the_publish_check_covers_this_file_and_passes(config):
    script = REPO_ROOT / "scripts" / "check_publish_binds.py"
    spec = importlib.util.spec_from_file_location("check_publish_binds", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert REPO_ROOT / COMPOSE_FILE in module._compose_files(REPO_ROOT)
    assert module.check_config(config, COMPOSE_FILE) == []


# --- secrets --------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", SECRETS)
def test_rendering_fails_without_a_secret_and_names_it(tmp_path, missing):
    values = {name: value for name, value in VALUES.items() if name != missing}
    result = render(write_env(tmp_path / "env", values))
    assert result.returncode != 0
    assert re.search(rf"\b{missing}\b", result.stderr)


def test_compose_file_names_every_secret_and_holds_none(example):
    text = (REPO_ROOT / COMPOSE_FILE).read_text()
    used = re.findall(r"\$\{(\w+)([^}]*)\}", text)
    assert {name for name, _ in used} == set(SECRETS)
    assert {rest for _, rest in used} == {":?set in .env"}
    assert not [name for name in SECRETS if example[name] in text]


def test_example_values_are_fake_and_fit_the_formats(example):
    assert set(SECRETS) <= set(example)
    formats = {
        "LANGFUSE_ENCRYPTION_KEY": "0" * 64,
        "LANGFUSE_PUBLIC_KEY": "pk-lf-example-not-a-secret",
        "LANGFUSE_SECRET_KEY": "sk-lf-example-not-a-secret",
        "LANGFUSE_USER_EMAIL": "grader@example.com",
    }
    for name in SECRETS:
        assert example[name] == formats.get(name, "example-not-a-secret")


def test_encryption_key_of_only_digits_stays_a_string(services):
    for name in LANGFUSE:
        assert services[name]["environment"]["ENCRYPTION_KEY"] == "0" * 64


# --- environment ----------------------------------------------------------------------------


def test_worker_environment_is_exactly_the_shared_one(distinct):
    assert distinct["langfuse-worker"]["environment"] == SHARED_ENVIRONMENT


def test_web_environment_adds_the_account_and_its_keys(distinct):
    assert distinct["langfuse-web"]["environment"] == SHARED_ENVIRONMENT | WEB_ENVIRONMENT


def test_telemetry_and_sign_up_are_off(services):
    for name in LANGFUSE:
        assert services[name]["environment"]["TELEMETRY_ENABLED"] == "false"
    assert services["langfuse-web"]["environment"]["AUTH_DISABLE_SIGNUP"] == "true"


def test_stores_expect_what_langfuse_sends(distinct):
    assert distinct["postgres"]["environment"] == {
        "POSTGRES_DB": "langfuse",
        "POSTGRES_PASSWORD": "example-langfuse-db-password",
        "TZ": "UTC",
        "PGTZ": "UTC",
    }
    assert distinct["clickhouse"]["environment"] == {
        "CLICKHOUSE_USER": "clickhouse",
        "CLICKHOUSE_PASSWORD": "example-langfuse-clickhouse-password",
        "TZ": "UTC",
    }
    assert distinct["redis"]["command"] == [
        "redis-server",
        "--requirepass",
        "example-langfuse-redis-password",
        "--maxmemory-policy",
        "noeviction",
    ]
    assert distinct["redis"]["environment"] == {"REDISCLI_AUTH": "example-langfuse-redis-password"}
    filestore = distinct["filestore"]["environment"]
    assert filestore["ROOT_ACCESS_KEY"] == "example-langfuse-s3-access-key"
    assert filestore["ROOT_SECRET_KEY"] == "example-langfuse-s3-secret-key"


# --- images, limits and hardening -----------------------------------------------------------


@pytest.mark.parametrize("name", SERVICES)
def test_image_is_the_pinned_one(services, stage_01, name):
    image = services[name]["image"]
    assert re.search(r"@sha256:[0-9a-f]{64}$", image)
    if name in SAME_IMAGE:
        assert image == stage_01["services"][SAME_IMAGE[name]]["image"]
    else:
        assert image == IMAGES[name]


@pytest.mark.parametrize("name", SERVICES)
def test_service_has_cpu_and_memory_limits(services, name):
    assert services[name]["cpus"] > 0
    assert int(services[name]["mem_limit"]) == MEMORY_MB[name] * 1024 * 1024


@pytest.mark.parametrize("name", SERVICES)
def test_service_is_hardened(services, name):
    service = services[name]
    assert not service.get("privileged")
    if name == "postgres":
        # It starts as root to prepare its volume, like the one in base.yaml.
        assert not service.get("cap_add")
        return
    assert service["cap_drop"] == ["ALL"]
    assert service.get("cap_add") == (["CHOWN"] if name == "filestore-init" else None)
    assert service["security_opt"] == ["no-new-privileges:true"]


def test_clickhouse_and_redis_do_not_start_as_root(services):
    """Without capabilities, root could not switch to the user these images run as."""
    assert services["clickhouse"]["user"] == "101:101"
    assert services["redis"]["user"] == "redis"


@pytest.mark.parametrize("name", SERVICES)
def test_service_logs_like_base_yaml(services, stage_01, name):
    assert services[name]["logging"]["driver"] == "gelf"
    assert services[name]["logging"] == stage_01["services"]["postgres"]["logging"]


@pytest.mark.parametrize("name", ["filestore", *HELPERS])
def test_file_store_is_set_up_like_the_one_of_stage_01(services, stage_01, name):
    ours, model = services[name], stage_01["services"][SAME_IMAGE[name]]
    same = ("user", "read_only", "cap_drop", "cap_add", "security_opt", "network_mode", "restart")
    same += ("cpus", "mem_limit", "healthcheck")
    assert {k: ours.get(k) for k in same} == {k: model.get(k) for k in same}
    settings = [
        {k: v for k, v in (s.get("environment") or {}).items() if k.startswith("VGW_")}
        for s in (ours, model)
    ]
    assert settings[0] == settings[1]


def test_helpers_prepare_the_volume_and_the_bucket_langfuse_uses(services):
    root = services["filestore"]["environment"]["VGW_BACKEND_ARG"]
    bucket = services["langfuse-web"]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_BUCKET"]
    owner = services["filestore"]["user"]
    assert services["filestore-init"]["entrypoint"] == ["chown", owner, root]
    assert services["bucket-init"]["entrypoint"] == ["mkdir", "-p", f"{root}/{bucket}"]
    assert services["bucket-init"]["user"] == owner


# --- health and order -----------------------------------------------------------------------


@pytest.mark.parametrize("name", HEALTHCHECKS)
def test_healthcheck(services, name):
    assert " ".join(services[name]["healthcheck"]["test"]) == HEALTHCHECKS[name]


@pytest.mark.parametrize("name", LANGFUSE)
def test_langfuse_has_time_for_the_first_migrations(services, name):
    assert services[name]["healthcheck"]["start_period"] == "2m0s"


@pytest.mark.parametrize("name", LANGFUSE)
def test_langfuse_waits_for_the_stores_and_the_bucket(services, name):
    conditions = {dep: d["condition"] for dep, d in services[name]["depends_on"].items()}
    assert conditions == {store: "service_healthy" for store in STORES} | {
        "bucket-init": "service_completed_successfully"
    }


def test_file_store_starts_between_its_helpers(services):
    order = {
        name: {dep: d["condition"] for dep, d in services[name]["depends_on"].items()}
        for name in ("filestore", "bucket-init")
    }
    assert order == {
        "filestore": {"filestore-init": "service_completed_successfully"},
        "bucket-init": {"filestore": "service_healthy"},
    }


@pytest.mark.parametrize("name", [*LANGFUSE, *STORES])
def test_long_running_service_restarts(services, name):
    assert services[name]["restart"] == "unless-stopped"

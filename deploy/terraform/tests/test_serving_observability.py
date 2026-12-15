"""Offline guards on stage 01's service environments, metrics and tracing: no terraform binary,
AWS or network needed.

A small interpreter for the HCL subset these files use evaluates 01-app's ecs.tf and
observability.tf with made-up inputs. The workspace is in 01-data, so its ARN and endpoint
are read from 01-data's outputs, as the handoff between the layers does. The checks then run
on the containers, collector configs and policies terraform would render, once with
enable_tracing off and once with it on, and on the environments with each inference_backend.
serving_env.tftest.hcl, serving_observability.tftest.hcl and data.tftest.hcl check the same
settings with terraform itself, in CI.
"""

import json
import math
import operator
import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from lab_serving.settings import ServingSettings
from labkit.settings import load_settings

TERRAFORM = Path(__file__).resolve().parent.parent
ROOT = TERRAFORM / "01-app"
DATA = TERRAFORM / "01-data"
SERVICES = ("admission", "worker", "autoscaler")
SCRAPE_TARGETS = {
    "admission": "localhost:8080",
    "worker": "localhost:9100",
    "autoscaler": "localhost:9100",
}
TRACING = pytest.mark.parametrize("tracing", [False, True], ids=["tracing-off", "tracing-on"])

# Fictitious inputs. The region differs from the default, so a hard-coded region is caught.
REGION = "eu-west-1"
DIGEST = "sha256:" + "0a1b2c3d" * 8
WORKSPACE_ARN = f"arn:aws:aps:{REGION}:000000000000:workspace/ws-example"
WORKSPACE_ENDPOINT = f"https://aps-workspaces.{REGION}.amazonaws.com/workspaces/ws-example/"
OTLP_ENV = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"}
QUEUE_URL = f"https://sqs.{REGION}.amazonaws.com/000000000000/example-jobs"
BUCKET = "example-results"
VLLM_URL = "http://internal-example.example.com:8000"
MODEL = "lab-fictional-chat-7b"
ASG = "example-gpu"


# ---------------------------------------------------------------------------
# A small interpreter for the HCL subset these files use. Every expression is parsed into a
# function of its scope, so conditionals and for expressions are evaluated only when needed.
# Anything outside the subset raises.
# ---------------------------------------------------------------------------

Expr = Callable[[dict], object]
TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|\d+|[A-Za-z_][\w-]*|=>|==|>=|&&|[{}\[\]().,:?=!]')


def _merge(*maps: dict) -> dict:
    merged = {}
    for item in maps:
        merged |= item
    return merged


def _regex(pattern: str, value: str) -> re.Match | None:
    # Terraform's $ matches only at the very end. Python's also matches before a newline.
    assert pattern.startswith("^") and pattern.endswith("$"), f"unanchored {pattern}"
    return re.search(pattern[:-1] + r"\Z", value)


FUNCTIONS = {
    "merge": _merge,
    "toset": list,
    "regex": _regex,
    "can": bool,
    "concat": lambda *lists: [item for items in lists for item in items],
    "trimprefix": str.removeprefix,
    "trimsuffix": str.removesuffix,
    "tostring": str,
    "floor": math.floor,
    # The encoded value is kept as data, which is what the checks read.
    "jsonencode": lambda value: value,
    "yamlencode": lambda value: value,
}


class Body:
    def __init__(self):
        self.attrs: dict[str, Expr] = {}
        self.blocks: list[tuple[str, tuple[str, ...], Body]] = []


class Parser:
    def __init__(self, text: str):
        lines = text.splitlines()
        text = "\n".join("" if line.lstrip().startswith("#") else line for line in lines)
        self.tokens = []
        at = 0
        while rest := text[at:].lstrip():
            at = len(text) - len(rest)
            match = TOKEN.match(text, at)
            assert match, f"cannot read {rest[:40]!r}"
            self.tokens.append(match[0])
            at = match.end()
        self.at = 0

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def next(self) -> str:
        self.at += 1
        return self.tokens[self.at - 1]

    def accept(self, token: str) -> bool:
        if self.peek() == token:
            self.at += 1
            return True
        return False

    def expect(self, token: str) -> None:
        assert self.accept(token), f"expected {token!r}, got {self.tokens[self.at : self.at + 5]}"

    def body(self) -> Body:
        body = Body()
        while self.peek() not in ("", "}"):
            name = self.next()
            if self.accept("="):
                assert name not in body.attrs, f"duplicate {name}"
                body.attrs[name] = self.expr()
                continue
            labels = []
            while self.peek().startswith('"'):
                labels.append(json.loads(self.next()))
            self.expect("{")
            body.blocks.append((name, tuple(labels), self.body()))
            self.expect("}")
        return body

    def expr(self) -> Expr:
        test = self.comparison()
        while self.accept("&&"):
            test = self.binary(operator.and_, test, self.comparison())
        if not self.accept("?"):
            return test
        yes = self.expr()
        self.expect(":")
        no = self.expr()
        return lambda scope: yes(scope) if test(scope) else no(scope)

    def comparison(self) -> Expr:
        value = self.operand()
        for token, compare in (("==", operator.eq), (">=", operator.ge)):
            if self.accept(token):
                return self.binary(compare, value, self.operand())
        return value

    def operand(self) -> Expr:
        if self.accept("!"):
            negated = self.operand()
            return lambda scope: not negated(scope)
        value = self.primary()
        while self.peek() in (".", "["):
            if self.accept("."):
                key = self.constant(self.next())
            else:
                self.expect("[")
                key = self.expr()
                self.expect("]")
            value = self.index(value, key)
        return value

    @staticmethod
    def constant(value: object) -> Expr:
        return lambda scope: value

    @staticmethod
    def binary(apply: Callable, left: Expr, right: Expr) -> Expr:
        return lambda scope: apply(left(scope), right(scope))

    @staticmethod
    def index(value: Expr, key: Expr) -> Expr:
        return lambda scope: value(scope)[key(scope)]

    def primary(self) -> Expr:
        token = self.next()
        if token == "[":
            return self.for_each("]") if self.accept("for") else self.items("]", list)
        if token == "{":
            return self.for_each("}") if self.accept("for") else self.object()
        if token.startswith('"'):
            return self.template(json.loads(token))
        if token.isdigit():
            return self.constant(int(token))
        if token in ("true", "false"):
            return self.constant(token == "true")
        assert re.match(r"\w", token), f"unexpected {token!r}"
        if self.accept("("):
            return self.items(")", lambda args: FUNCTIONS[token](*args))
        return lambda scope: scope[token]

    def template(self, text: str) -> Expr:
        # Every other part is the inside of a ${...}.
        parts = [
            Parser(part).expr() if i % 2 else self.constant(part)
            for i, part in enumerate(re.split(r"\$\{([^}]*)\}", text))
        ]
        return lambda scope: "".join(str(part(scope)) for part in parts)

    def items(self, close: str, build: Callable[[list], object]) -> Expr:
        items = []
        while not self.accept(close):
            items.append(self.expr())
            if not self.accept(","):
                self.expect(close)
                break
        return lambda scope: build([item(scope) for item in items])

    def object(self) -> Expr:
        entries = {}
        while not self.accept("}"):
            token = self.next()
            key = json.loads(token) if token.startswith('"') else token
            assert key not in entries, f"duplicate key {key}"
            self.expect("=")
            entries[key] = self.expr()
            self.accept(",")
        return lambda scope: {key: value(scope) for key, value in entries.items()}

    def for_each(self, close: str) -> Expr:
        key_name = self.next()
        self.expect(",")
        value_name = self.next()
        self.expect("in")
        source = self.expr()
        self.expect(":")
        first = self.expr()
        second = None
        if close == "}":
            self.expect("=>")
            second = self.expr()
        self.expect(close)

        def evaluate(scope: dict) -> object:
            # Terraform iterates a map in key order.
            scopes = [
                {**scope, key_name: key, value_name: value}
                for key, value in sorted(source(scope).items())
            ]
            if second is None:
                return [first(inner) for inner in scopes]
            return {first(inner): second(inner) for inner in scopes}

        return evaluate


class Locals:
    """The root's locals, each evaluated when it is read."""

    def __init__(self, exprs: dict[str, Expr], scope: dict):
        self.exprs, self.scope = exprs, scope

    def __getitem__(self, name: str) -> object:
        return self.exprs[name](self.scope)


def _parse(name: str, root: Path = ROOT) -> Body:
    path = root / name
    assert path.is_file(), f"missing {path}"
    parser = Parser(path.read_text())
    body = parser.body()
    assert parser.peek() == "", f"{name}: stopped at {parser.peek()!r}"
    return body


def _variable(name: str) -> Body:
    (variable,) = [
        body
        for kind, labels, body in _parse("variables.tf").blocks
        if (kind, labels) == ("variable", (name,))
    ]
    return variable


def _data_output(name: str) -> object:
    """The value of one of 01-data's outputs about the workspace."""
    (output,) = [
        body
        for kind, labels, body in _parse("outputs.tf", DATA).blocks
        if (kind, labels) == ("output", (name,))
    ]
    workspace = {"arn": WORKSPACE_ARN, "prometheus_endpoint": WORKSPACE_ENDPOINT}
    return output.attrs["value"]({"aws_prometheus_workspace": {"serving": workspace}})


def _scope(tracing: bool | None, **values: object) -> dict:
    """The names the files refer to. None leaves enable_tracing at its declared default.

    `values` replaces the value of any variable.
    """
    variables = {
        labels[0]: body.attrs["default"]({})
        for kind, labels, body in _parse("variables.tf").blocks
        if kind == "variable" and "default" in body.attrs
    }
    variables |= {
        "aws_region": REGION,
        "adot_image_digest": DIGEST,
        "serving_image_digest": "sha256:" + "4e5f6a7b" * 8,
        "ecr_repository_url": f"000000000000.dkr.ecr.{REGION}.amazonaws.com/ai-systems-lab-01",
        "worker_env": {"LAB_LOG_LEVEL": "INFO"},
        "prometheus_workspace_arn": _data_output("prometheus_workspace_arn"),
        "prometheus_endpoint": _data_output("prometheus_endpoint"),
        "inference_backend": "vllm",
        "jobs_queue_url": QUEUE_URL,
        "results_bucket_name": BUCKET,
        "vllm_base_url": VLLM_URL,
        "served_model_name": MODEL,
        "vllm_max_model_len": 4096,
        "gpu_asg_name": ASG,
        "gpu_max_size": 2,
    }
    if tracing is not None:
        variables["enable_tracing"] = tracing
    assert set(values) <= {labels[0] for _, labels, _ in _parse("variables.tf").blocks}
    variables |= values
    scope = {
        "var": variables,
        "aws_cloudwatch_log_group": {"service": {s: {"name": f"/logs/{s}"} for s in SERVICES}},
        "aws_iam_role": {"task": {s: {"id": f"{s}-task-role"} for s in SERVICES}},
    }
    exprs = {}
    for name in ("main.tf", "ecs.tf", "observability.tf"):
        for kind, _, body in _parse(name).blocks:
            if kind == "locals":
                exprs |= body.attrs
    scope["local"] = Locals(exprs, scope)
    return scope


def _resources(file_name: str, resource_type: str) -> dict[str, Body]:
    return {
        labels[1]: body
        for kind, labels, body in _parse(file_name).blocks
        if kind == "resource" and labels[0] == resource_type
    }


def _containers(service: str, tracing: bool | None, **values: object) -> tuple[dict, dict]:
    """(service container, sidecar) as rendered. Fails on any other list of containers."""
    definitions = _resources("ecs.tf", "aws_ecs_task_definition")
    assert sorted(definitions) == sorted(SERVICES)
    containers = definitions[service].attrs["container_definitions"](_scope(tracing, **values))
    assert [container["name"] for container in containers] == [service, "adot"]
    return tuple(containers)


def _config(service: str, tracing: bool | None, **values: object) -> dict:
    """The collector config in the sidecar's environment."""
    _, sidecar = _containers(service, tracing, **values)
    (variable,) = sidecar["environment"]
    assert variable["name"] == "AOT_CONFIG_CONTENT"
    return variable["value"]


def _keys(value: object) -> set[str]:
    """Every key at any depth."""
    if isinstance(value, dict):
        return set(value).union(*(_keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(item) for item in value))
    return set()


def _policies(tracing: bool | None) -> dict[tuple[str, str], list[dict]]:
    """The statements of each inline policy in observability.tf, by (role, policy name)."""
    found = {}
    for body in _resources("observability.tf", "aws_iam_role_policy").values():
        assert body.blocks == []
        for key in body.attrs["for_each"](_scope(tracing)):
            scope = {**_scope(tracing), "each": {"key": key}}
            name = (body.attrs["role"](scope), body.attrs["name"](scope))
            assert name not in found, f"duplicate policy {name}"
            found[name] = body.attrs["policy"](scope)["Statement"]
    return found


# ---------------------------------------------------------------------------
# Service environments
# ---------------------------------------------------------------------------

# Every variable ecs.tf sets, whatever the service's own map holds.
FIXED_ENV = {
    "LAB_AWS_REGION": REGION,
    "LAB_QUEUE_BACKEND": "sqs",
    "LAB_JOB_QUEUE_URL": QUEUE_URL,
}
RESULTS_ENV = {"LAB_OBJECT_STORE_BACKEND": "s3", "LAB_RESULTS_BUCKET": BUCKET}
FIXED_SERVICE_ENV = {
    "admission": {**RESULTS_ENV, "LAB_HTTP_HOST": "0.0.0.0", "LAB_HTTP_PORT": "8080"},
    "worker": RESULTS_ENV,
    # No results bucket: the autoscaler has no permission on it.
    "autoscaler": {},
}
FIXED_BACKEND_ENV = {
    "vllm": {
        "LAB_VLLM_BASE_URL": VLLM_URL,
        "LAB_VLLM_MODEL": MODEL,
        "LAB_VLLM_MAX_MODEL_LEN": "4096",
    },
    "bedrock": {},
}
ACTUATOR_ENV = {
    "vllm": {
        "LAB_AUTOSCALER_ACTUATOR": "asg",
        "LAB_ASG_NAME": ASG,
        "LAB_AUTOSCALER_MAX_REPLICAS": "2",
    },
    "bedrock": {"LAB_AUTOSCALER_ACTUATOR": "dry_run"},
}
# What the service's own map must add before the settings load.
OWN_ENV = {"vllm": {}, "bedrock": {"LAB_BEDROCK_MODEL_ID": "example.text-model-v1:0"}}
EACH_BACKEND = pytest.mark.parametrize("backend", ["vllm", "bedrock"])


def _fixed_env(service: str, backend: str) -> dict[str, str]:
    return {
        "LAB_SERVICE_NAME": service,
        "LAB_INFERENCE_BACKEND": backend,
        **FIXED_ENV,
        **FIXED_SERVICE_ENV[service],
        **FIXED_BACKEND_ENV[backend],
        **(ACTUATOR_ENV[backend] if service == "autoscaler" else {}),
    }


def _environment(service: str, backend: str, own: dict[str, str]) -> dict[str, str]:
    """The service container's environment when its own map is `own`."""
    values = {"inference_backend": backend, f"{service}_env": own}
    container, _ = _containers(service, None, **values)
    environment = {entry["name"]: entry["value"] for entry in container["environment"]}
    assert len(environment) == len(container["environment"])
    return environment


@EACH_BACKEND
@pytest.mark.parametrize("service", SERVICES)
def test_environment_is_exactly_the_fixed_values_plus_the_services_own_map(service, backend):
    own = {"LAB_LOG_LEVEL": "DEBUG", "LAB_EXAMPLE": service}
    assert _environment(service, backend, own) == _fixed_env(service, backend) | own
    assert _environment(service, backend, {}) == _fixed_env(service, backend)


@EACH_BACKEND
@pytest.mark.parametrize("service", SERVICES)
def test_the_services_own_map_cannot_override_a_fixed_value(service, backend):
    fixed = _fixed_env(service, backend)
    assert _environment(service, backend, dict.fromkeys(fixed, "wrong")) == fixed


@EACH_BACKEND
@pytest.mark.parametrize("service", SERVICES)
def test_serving_settings_load_from_the_environment(service, backend, monkeypatch):
    for name in list(os.environ):
        if name.startswith("LAB_") or name in ("QUEUE_ENDPOINT", "S3_ENDPOINT"):
            monkeypatch.delenv(name)
    for name, value in _environment(service, backend, OWN_ENV[backend]).items():
        monkeypatch.setenv(name, value)
    settings = load_settings(ServingSettings)
    assert settings.service_name == service
    assert settings.aws_region == REGION
    assert settings.inference_backend == backend
    assert (settings.queue_backend, settings.job_queue_url) == ("sqs", QUEUE_URL)
    if service != "autoscaler":
        assert (settings.object_store_backend, settings.results_bucket) == ("s3", BUCKET)
    if backend == "vllm":
        assert (settings.vllm_base_url, settings.vllm_model) == (VLLM_URL, MODEL)
        assert settings.vllm_max_model_len == 4096
    if service == "autoscaler" and backend == "vllm":
        assert (settings.autoscaler_actuator, settings.asg_name) == ("asg", ASG)
    else:
        assert settings.autoscaler_actuator == "dry_run"


# ---------------------------------------------------------------------------
# Sidecar container
# ---------------------------------------------------------------------------


@TRACING
@pytest.mark.parametrize("service", SERVICES)
def test_sidecar_container_is_exactly_as_specified(service, tracing):
    _, sidecar = _containers(service, tracing)
    # The exact key set also proves there are no mounts, ports or secrets.
    assert {key: value for key, value in sidecar.items() if key != "environment"} == {
        "name": "adot",
        "image": f"public.ecr.aws/aws-observability/aws-otel-collector@{DIGEST}",
        "essential": False,
        "cpu": 32,
        "memoryReservation": 64,
        "memory": 160,
        "user": "4317:4317",
        "readonlyRootFilesystem": True,
        "linuxParameters": {"capabilities": {"drop": ["ALL"]}},
        "logConfiguration": {
            "logDriver": "awslogs",
            "options": {
                "awslogs-group": f"/logs/{service}",
                "awslogs-region": REGION,
                "awslogs-stream-prefix": "adot",
            },
        },
    }


def test_every_sidecar_image_is_pinned_by_a_sha256_digest():
    for service in SERVICES:
        _, sidecar = _containers(service, None)
        assert re.fullmatch(r"[a-z0-9./-]+@sha256:[0-9a-f]{64}", sidecar["image"]), service


def test_sidecar_config_is_rendered_as_yaml():
    text = (ROOT / "observability.tf").read_text()
    assert re.findall(r'"AOT_CONFIG_CONTENT", value = (\w+)\(', text) == ["yamlencode"]


def test_adot_image_digest_is_required_and_accepts_only_a_sha256_digest():
    variable = _variable("adot_image_digest")
    assert "default" not in variable.attrs
    ((kind, _, validation),) = variable.blocks
    assert kind == "validation"

    def accepts(value: str) -> bool:
        return validation.attrs["condition"]({"var": {"adot_image_digest": value}})

    assert accepts(DIGEST)
    for bad in (
        "",
        "latest",
        "v0.47.0",
        DIGEST.removeprefix("sha256:"),
        DIGEST[:-1],
        DIGEST + "0",
        DIGEST[:-1] + "g",
        DIGEST.upper(),
        DIGEST + "\n",
    ):
        assert not accepts(bad), repr(bad)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _own_job(service: str) -> dict:
    return {
        "job_name": service,
        "metrics_path": "/metrics",
        "scrape_interval": "60s",
        "static_configs": [{"targets": [SCRAPE_TARGETS[service]]}],
    }


@TRACING
@EACH_BACKEND
@pytest.mark.parametrize("service", SERVICES)
def test_sidecar_scrapes_its_own_service_every_60_s(service, backend, tracing):
    receiver = _config(service, tracing, inference_backend=backend)["receivers"]["prometheus"]
    assert sorted(receiver) == ["config"]
    assert sorted(receiver["config"]) == ["scrape_configs"]
    jobs = receiver["config"]["scrape_configs"]
    assert jobs[0] == _own_job(service)
    # Only one autoscaler task runs, so only its collector also scrapes vLLM.
    others = ["vllm"] if (service, backend) == ("autoscaler", "vllm") else []
    assert [job["job_name"] for job in jobs[1:]] == others


@TRACING
@pytest.mark.parametrize(
    ("url", "target"),
    [
        (VLLM_URL, "internal-example.example.com:8000"),
        ("http://other-example.example.com:9001", "other-example.example.com:9001"),
    ],
)
def test_autoscalers_sidecar_scrapes_vllm_at_the_services_address_every_15_s(url, target, tracing):
    config = _config("autoscaler", tracing, inference_backend="vllm", vllm_base_url=url)
    assert config["receivers"]["prometheus"]["config"]["scrape_configs"][1:] == [
        {
            "job_name": "vllm",
            "metrics_path": "/metrics",
            "scrape_interval": "15s",
            "static_configs": [{"targets": [target]}],
        }
    ]


@pytest.mark.parametrize("service", SERVICES)
def test_backend_changes_only_the_scrape_jobs_of_the_sidecar(service):
    def without_scrape_jobs(backend: str) -> dict:
        _, sidecar = _containers(service, None, inference_backend=backend)
        sidecar["environment"][0]["value"]["receivers"]["prometheus"]["config"].clear()
        return sidecar

    assert without_scrape_jobs("vllm") == without_scrape_jobs("bedrock")


@TRACING
@pytest.mark.parametrize("service", SERVICES)
def test_metrics_are_remote_written_to_the_workspace_with_sigv4(service, tracing):
    config = _config(service, tracing)
    assert config["exporters"]["prometheusremotewrite"] == {
        "endpoint": f"{WORKSPACE_ENDPOINT}api/v1/remote_write",
        "auth": {"authenticator": "sigv4auth"},
        "resource_to_telemetry_conversion": {"enabled": True},
    }
    assert config["extensions"] == {"sigv4auth": {"region": REGION, "service": "aps"}}
    assert config["service"]["extensions"] == ["sigv4auth"]
    assert config["service"]["pipelines"]["metrics"] == {
        "receivers": ["prometheus"],
        "processors": ["memory_limiter", "resourcedetection", "batch"],
        "exporters": ["prometheusremotewrite"],
    }


@TRACING
@pytest.mark.parametrize("service", SERVICES)
def test_processors_limit_memory_and_keep_only_the_task_id(service, tracing):
    processors = _config(service, tracing)["processors"]
    assert sorted(processors) == ["batch", "memory_limiter", "resourcedetection"]
    assert processors["batch"] == {}
    assert processors["memory_limiter"] == {"check_interval": "1s", "limit_mib": 120}
    detection = processors["resourcedetection"]
    assert sorted(detection) == ["detectors", "ecs"]
    assert detection["detectors"] == ["ecs"]
    assert sorted(detection["ecs"]) == ["resource_attributes"]
    # Every attribute the ecs detector can set is listed, because they default to enabled.
    assert detection["ecs"]["resource_attributes"] == {
        name: {"enabled": name == "aws.ecs.task.id"}
        for name in (
            "aws.ecs.cluster.arn",
            "aws.ecs.launchtype",
            "aws.ecs.task.arn",
            "aws.ecs.task.family",
            "aws.ecs.task.id",
            "aws.ecs.task.revision",
            "aws.log.group.arns",
            "aws.log.group.names",
            "aws.log.stream.arns",
            "aws.log.stream.names",
            "cloud.account.id",
            "cloud.availability_zone",
            "cloud.platform",
            "cloud.provider",
            "cloud.region",
        )
    }


@TRACING
@pytest.mark.parametrize("service", SERVICES)
def test_pipelines_name_only_defined_components_and_use_all_of_them(service, tracing):
    config = _config(service, tracing)
    assert sorted(config) == ["exporters", "extensions", "processors", "receivers", "service"]
    assert sorted(config["service"]) == ["extensions", "pipelines"]
    for kind in ("receivers", "processors", "exporters"):
        used = {name for p in config["service"]["pipelines"].values() for name in p[kind]}
        assert used == set(config[kind]), kind
    assert set(config["service"]["extensions"]) == set(config["extensions"])


# ---------------------------------------------------------------------------
# Tracing
# ---------------------------------------------------------------------------


def test_enable_tracing_is_a_bool_defaulting_to_false():
    variable = _variable("enable_tracing")
    assert variable.attrs["type"]({"bool": "bool"}) == "bool"
    assert variable.attrs["default"]({}) is False


@pytest.mark.parametrize("service", SERVICES)
def test_by_default_nothing_for_tracing_is_rendered(service):
    config = _config(service, None)
    assert config == _config(service, False)
    assert _keys(config) & {"otlp", "awsxray", "traces"} == set()
    container, _ = _containers(service, None)
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in {e["name"] for e in container["environment"]}
    statements = [s for policy in _policies(None).values() for s in policy]
    assert [a for s in statements for a in s["Action"] if a.startswith("xray:")] == []


@pytest.mark.parametrize("service", SERVICES)
def test_tracing_adds_only_an_otlp_to_xray_pipeline_to_the_config(service):
    config = _config(service, True)
    assert config["receivers"].pop("otlp") == {
        "protocols": {"http": {"endpoint": "localhost:4318"}}
    }
    assert config["exporters"].pop("awsxray") == {"region": REGION}
    assert config["service"]["pipelines"].pop("traces") == {
        "receivers": ["otlp"],
        "processors": ["memory_limiter", "batch"],
        "exporters": ["awsxray"],
    }
    assert config == _config(service, False)


@pytest.mark.parametrize("service", SERVICES)
def test_tracing_adds_only_the_otlp_endpoint_to_the_service_container(service):
    off, _ = _containers(service, False)
    on, _ = _containers(service, True)
    before = {e["name"]: e["value"] for e in off.pop("environment")}
    after = {e["name"]: e["value"] for e in on.pop("environment")}
    assert after == before | OTLP_ENV
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in before
    assert on == off


# ---------------------------------------------------------------------------
# Permissions, workspace and inputs
# ---------------------------------------------------------------------------

WRITE_METRICS = [
    {
        "Sid": "WriteMetrics",
        "Effect": "Allow",
        "Action": ["aps:RemoteWrite"],
        "Resource": [WORKSPACE_ARN],
    }
]
WRITE_TRACES = [
    {
        "Sid": "WriteTraces",
        "Effect": "Allow",
        "Action": ["xray:PutTraceSegments"],
        "Resource": ["*"],
    }
]


def test_by_default_each_task_role_may_only_write_to_the_one_workspace():
    expected = {(f"{service}-task-role", "write-metrics"): WRITE_METRICS for service in SERVICES}
    assert _policies(None) == expected


def test_tracing_adds_one_xray_write_policy_per_task_role():
    traces = {(f"{service}-task-role", "write-traces"): WRITE_TRACES for service in SERVICES}
    assert _policies(True) == _policies(False) | traces


def test_everything_is_destroyed_with_the_stack():
    found = _parse("metrics.tf", DATA).blocks + _parse("observability.tf").blocks
    assert sorted(labels for kind, labels, _ in found if kind == "resource") == [
        ("aws_iam_role_policy", "write_metrics"),
        ("aws_iam_role_policy", "write_traces"),
        ("aws_prometheus_workspace", "serving"),
    ]
    # No lifecycle block, so no prevent_destroy.
    assert [body.blocks for kind, _, body in found if kind == "resource"] == [[], [], []]


def test_query_endpoint_output_is_the_workspace_base_url():
    assert _data_output("amp_query_endpoint") == WORKSPACE_ENDPOINT.rstrip("/")


def test_example_shows_both_inputs_after_the_serving_image():
    text = (ROOT / "terraform.tfvars.example").read_text()
    order = [
        "\nserving_image_digest",
        "\nadot_image_digest",
        "\n# enable_tracing",
        "\n# admission_env",
    ]
    positions = [text.index(name) for name in order]
    assert positions == sorted(positions)
    assert re.search(r'(?m)^adot_image_digest = "sha256:<[a-z0-9-]+>"$', text)
    assert re.search(r"(?m)^# enable_tracing\s*= false\b", text)

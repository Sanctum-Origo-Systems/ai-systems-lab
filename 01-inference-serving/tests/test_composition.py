import asyncio
import os
import socket

import pytest
from lab_serving.backends.base import GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.composition import (
    BACKEND_BUILDERS,
    FAKE_KV_BYTES_PER_TOKEN,
    build_backend,
    build_object_store,
    build_queue,
)
from lab_serving.settings import ServingSettings
from labkit.objectstore import InMemoryObjectStore
from labkit.objectstore_s3 import S3ObjectStore
from labkit.queue import InMemoryQueue
from labkit.queue_sqs import SqsQueue
from labkit.settings import SettingsError, load_settings

QUEUE_URL = "http://elasticmq.test:9324/000000000000/jobs"

AWS_ENV_VARS = (
    "AWS_ENDPOINT_URL",
    "AWS_ENDPOINT_URL_SQS",
    "AWS_ENDPOINT_URL_S3",
    "AWS_DEFAULT_REGION",
    "AWS_REGION",
    "AWS_PROFILE",
    "AWS_SESSION_TOKEN",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("LAB_"):
            monkeypatch.delenv(name)
    for name in ("QUEUE_ENDPOINT", "S3_ENDPOINT", *AWS_ENV_VARS):
        monkeypatch.delenv(name, raising=False)
    # Keep real ~/.aws files out, and stop botocore probing EC2 metadata for credentials.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-test-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-test-secret")


@pytest.fixture
def no_network(monkeypatch):
    """Fail the test if anything opens a network connection."""

    def refuse(*args, **kwargs):
        raise AssertionError("unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def clock():
    return VirtualClock(start=0.0)


def load():
    return load_settings(ServingSettings)


def test_defaults_with_no_lab_variables():
    settings = load()

    assert settings.service_name == "lab-serving"
    assert settings.inference_backend == "fake"
    assert settings.admission_policy == "token_budget"
    assert settings.queue_backend == "memory"
    assert settings.object_store_backend == "memory"
    assert settings.autoscaler_actuator == "dry_run"
    assert settings.http_host == "127.0.0.1"
    assert settings.http_port == 8080
    assert settings.admission_max_waiting == 4
    assert settings.admission_max_kv_usage == 0.9
    assert settings.admission_retry_after_s == 1
    assert settings.token_budget_tokens == 32768
    assert settings.token_budget_concurrency == 32
    assert settings.dispatch_concurrency == 16
    assert settings.quota_file is None
    assert settings.log_payloads is False
    assert settings.fake_max_num_seqs == 8
    assert settings.fake_kv_budget_tokens == 4096
    assert settings.fake_step_ms == 10


@pytest.mark.parametrize("policy", ["engine_metrics", "token_budget", "off"])
def test_every_admission_policy_is_a_valid_choice(monkeypatch, policy):
    monkeypatch.setenv("LAB_ADMISSION_POLICY", policy)

    assert load().admission_policy == policy


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("LAB_ADMISSION_POLICY", "fifo"),
        ("LAB_ADMISSION_MAX_WAITING", "0"),
        ("LAB_ADMISSION_MAX_KV_USAGE", "0"),
        ("LAB_ADMISSION_MAX_KV_USAGE", "1.5"),
        ("LAB_ADMISSION_RETRY_AFTER_S", "-1"),
        ("LAB_TOKEN_BUDGET_TOKENS", "0"),
        ("LAB_TOKEN_BUDGET_CONCURRENCY", "0"),
        ("LAB_DISPATCH_CONCURRENCY", "0"),
        ("LAB_FAKE_MAX_NUM_SEQS", "0"),
        ("LAB_HTTP_PORT", "70000"),
    ],
)
def test_out_of_range_tuning_value_names_the_variable(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)

    with pytest.raises(SettingsError, match=variable):
        load()


def test_tuning_values_come_from_env(monkeypatch):
    monkeypatch.setenv("LAB_ADMISSION_MAX_WAITING", "9")
    monkeypatch.setenv("LAB_ADMISSION_MAX_KV_USAGE", "0.75")
    monkeypatch.setenv("LAB_DISPATCH_CONCURRENCY", "3")
    monkeypatch.setenv("LAB_QUOTA_FILE", "/etc/lab/quotas.json")
    monkeypatch.setenv("LAB_LOG_PAYLOADS", "true")

    settings = load()

    assert settings.admission_max_waiting == 9
    assert settings.admission_max_kv_usage == 0.75
    assert settings.dispatch_concurrency == 3
    assert settings.quota_file == "/etc/lab/quotas.json"
    assert settings.log_payloads is True


def test_service_name_comes_from_env(monkeypatch):
    monkeypatch.setenv("LAB_SERVICE_NAME", "lab-serving-gateway")

    assert load().service_name == "lab-serving-gateway"


def test_default_settings_build_in_memory_adapters_and_fake_backend(clock):
    settings = load()

    assert isinstance(build_backend(settings, clock), FakeBackend)
    assert isinstance(build_queue(settings, clock), InMemoryQueue)
    assert isinstance(build_object_store(settings), InMemoryObjectStore)


@pytest.mark.parametrize(
    ("selector", "value", "required"),
    [
        ("LAB_INFERENCE_BACKEND", "vllm", "LAB_VLLM_BASE_URL"),
        ("LAB_INFERENCE_BACKEND", "bedrock", "LAB_BEDROCK_MODEL_ID"),
        ("LAB_QUEUE_BACKEND", "sqs", "LAB_JOB_QUEUE_URL"),
        ("LAB_OBJECT_STORE_BACKEND", "s3", "LAB_RESULTS_BUCKET"),
        ("LAB_AUTOSCALER_ACTUATOR", "asg", "LAB_ASG_NAME"),
    ],
)
def test_adapter_without_its_location_names_the_missing_variable(
    monkeypatch, selector, value, required
):
    monkeypatch.setenv(selector, value)

    with pytest.raises(SettingsError, match=required):
        load()


def test_empty_location_counts_as_missing(monkeypatch):
    monkeypatch.setenv("LAB_QUEUE_BACKEND", "sqs")
    monkeypatch.setenv("LAB_JOB_QUEUE_URL", "")

    with pytest.raises(SettingsError, match="LAB_JOB_QUEUE_URL"):
        load()


def test_every_missing_location_is_named_at_once(monkeypatch):
    monkeypatch.setenv("LAB_QUEUE_BACKEND", "sqs")
    monkeypatch.setenv("LAB_OBJECT_STORE_BACKEND", "s3")

    with pytest.raises(SettingsError) as excinfo:
        load()

    assert "LAB_JOB_QUEUE_URL" in str(excinfo.value)
    assert "LAB_RESULTS_BUCKET" in str(excinfo.value)


def test_unknown_selector_value_names_the_variable(monkeypatch):
    monkeypatch.setenv("LAB_QUEUE_BACKEND", "kafka")

    with pytest.raises(SettingsError, match="LAB_QUEUE_BACKEND"):
        load()


def test_asg_actuator_with_name_passes_validation(monkeypatch):
    monkeypatch.setenv("LAB_AUTOSCALER_ACTUATOR", "asg")
    monkeypatch.setenv("LAB_ASG_NAME", "lab-serving-workers")

    assert load().asg_name == "lab-serving-workers"


@pytest.mark.parametrize(
    ("backend", "location_var", "location"),
    [
        ("vllm", "LAB_VLLM_BASE_URL", "http://vllm.test:8000"),
        ("bedrock", "LAB_BEDROCK_MODEL_ID", "example.fictional-model-v1"),
    ],
)
def test_valid_unregistered_backend_fails_in_build_backend(
    monkeypatch, clock, backend, location_var, location
):
    monkeypatch.setenv("LAB_INFERENCE_BACKEND", backend)
    monkeypatch.setenv(location_var, location)
    settings = load()
    assert backend not in BACKEND_BUILDERS

    with pytest.raises(SettingsError, match="LAB_INFERENCE_BACKEND"):
        build_backend(settings, clock)


def test_fake_backend_is_shaped_by_settings(monkeypatch, clock):
    monkeypatch.setenv("LAB_FAKE_MAX_NUM_SEQS", "3")
    monkeypatch.setenv("LAB_FAKE_KV_BUDGET_TOKENS", "1600")
    monkeypatch.setenv("LAB_FAKE_STEP_MS", "25")

    backend = build_backend(load(), clock)

    assert FAKE_KV_BYTES_PER_TOKEN == 2 * 28 * 4 * 128 * 2
    config = backend.sim.config
    assert config.kv_bytes_per_token == FAKE_KV_BYTES_PER_TOKEN
    assert config.kv_budget_bytes == 1600 * FAKE_KV_BYTES_PER_TOKEN
    assert config.total_blocks == 1600 // config.block_size
    assert config.max_num_seqs == 3

    async def main():
        request = GenerateRequest(request_id="r1", prompt="hi", max_tokens=4, prompt_tokens=2)
        return [event.kind async for event in backend.stream(request)]

    kinds = asyncio.run(main())

    assert kinds == ["token"] * 4 + ["usage", "done"]
    # Four decode steps of 25 ms each on the injected clock.
    assert clock.now() == pytest.approx(4 * 0.025)


def test_in_memory_queue_uses_the_injected_clock(clock):
    queue = build_queue(load(), clock)
    queue.send("job-1")

    [first] = queue.receive(visibility_timeout=5)
    assert queue.receive() == []
    clock.advance(6)
    [again] = queue.receive()

    assert again.message_id == first.message_id
    assert again.receive_count == 2


def test_sqs_queue_is_built_without_a_network_call(monkeypatch, clock, no_network):
    monkeypatch.setenv("LAB_QUEUE_BACKEND", "sqs")
    monkeypatch.setenv("LAB_JOB_QUEUE_URL", QUEUE_URL)
    monkeypatch.setenv("QUEUE_ENDPOINT", "http://elasticmq.test:9324")

    queue = build_queue(load(), clock)

    assert isinstance(queue, SqsQueue)
    assert queue._url == QUEUE_URL
    assert queue._client.meta.endpoint_url == "http://elasticmq.test:9324"


def test_s3_object_store_is_built_without_a_network_call(monkeypatch, no_network):
    monkeypatch.setenv("LAB_OBJECT_STORE_BACKEND", "s3")
    monkeypatch.setenv("LAB_RESULTS_BUCKET", "lab-serving-results-test")
    monkeypatch.setenv("LAB_AWS_REGION", "eu-west-1")

    store = build_object_store(load())

    assert isinstance(store, S3ObjectStore)
    assert store._bucket == "lab-serving-results-test"
    assert store._client.meta.region_name == "eu-west-1"

"""The composition root: the one place that turns ServingSettings into objects.

Services call these builders at startup and pass the results down, so business
code never reads the environment or picks an adapter itself. Building the SQS
and S3 adapters, the bedrock backend and the asg actuator creates boto3 clients, and
building the vllm backend creates an httpx client; none of them makes a network call
until used.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TextIO

import httpx
from fastapi import FastAPI
from labkit.objectstore import InMemoryObjectStore, ObjectStore
from labkit.objectstore_s3 import S3ObjectStore, s3_client
from labkit.queue import InMemoryQueue, Queue
from labkit.queue_sqs import SqsQueue, sqs_client
from labkit.settings import SettingsError
from opentelemetry import trace
from prometheus_client import CollectorRegistry

from lab_serving.admission.app import create_app
from lab_serving.admission.policy import policy_from_settings
from lab_serving.admission.quotas import QuotaBook
from lab_serving.autoscaler.actuator import (
    AsgActuator,
    DryRunActuator,
    ScaleActuator,
    autoscaling_client,
)
from lab_serving.autoscaler.policy import ScalePolicy
from lab_serving.backends.base import InferenceBackend
from lab_serving.backends.bedrock import BedrockBackend, bedrock_client
from lab_serving.backends.fake import FakeBackend
from lab_serving.backends.vllm import VllmBackend
from lab_serving.clock import Clock, SystemClock
from lab_serving.jobs.api import Jobs
from lab_serving.jobs.store import JobStore
from lab_serving.settings import ServingSettings, env_name
from lab_serving.sim.engine import SimConfig, kv_bytes_per_token
from lab_serving.worker.worker import Worker

# Qwen2.5-7B: 28 layers, 4 KV heads, head_dim 128, fp16 cache.
FAKE_KV_BYTES_PER_TOKEN = kv_bytes_per_token(layers=28, kv_heads=4, head_dim=128)


@contextmanager
def _client_settings(*variables: str) -> Iterator[None]:
    """Turn a client's refusal of a malformed URL or region into a SettingsError.

    boto3 raises ValueError for both, and httpx raises InvalidURL.
    """
    try:
        yield
    except (ValueError, httpx.InvalidURL) as exc:
        raise SettingsError(f"cannot use {' or '.join(variables)}: {exc}") from exc


def _build_fake(settings: ServingSettings, clock: Clock) -> InferenceBackend:
    config = SimConfig(
        kv_bytes_per_token=FAKE_KV_BYTES_PER_TOKEN,
        kv_budget_bytes=settings.fake_kv_budget_tokens * FAKE_KV_BYTES_PER_TOKEN,
        max_num_seqs=settings.fake_max_num_seqs,
    )
    return FakeBackend(config, clock, step_seconds=settings.fake_step_ms / 1000)


VLLM_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0)


def _build_vllm(settings: ServingSettings, clock: Clock) -> InferenceBackend:
    # ServingSettings' validator already requires both when LAB_INFERENCE_BACKEND=vllm.
    if not (settings.vllm_base_url and settings.vllm_model):
        raise SettingsError(
            f"cannot build a vllm backend without {env_name('vllm_base_url')} "
            f"and {env_name('vllm_model')}"
        )
    # Local and EC2 deployments differ only in the URL. The client opens no connection
    # until first use, and its transport never retries; retry policy is the caller's.
    with _client_settings(env_name("vllm_base_url")):
        client = httpx.AsyncClient(
            base_url=settings.vllm_base_url,
            timeout=VLLM_TIMEOUT,
            transport=httpx.AsyncHTTPTransport(retries=0),
        )
    return VllmBackend(
        settings.vllm_base_url,
        settings.vllm_model,
        client,
        max_context_tokens=settings.vllm_max_model_len,
    )


def _build_bedrock(settings: ServingSettings, clock: Clock) -> InferenceBackend:
    # ServingSettings' validator already requires it when LAB_INFERENCE_BACKEND=bedrock.
    if not settings.bedrock_model_id:
        raise SettingsError(
            f"cannot build a bedrock backend without {env_name('bedrock_model_id')}"
        )
    with _client_settings(env_name("aws_region")):
        client = bedrock_client(settings.aws_region)
    return BedrockBackend(
        settings.bedrock_model_id,
        client,
        max_context_tokens=settings.bedrock_max_context_tokens,
    )


BACKEND_BUILDERS: dict[str, Callable[[ServingSettings, Clock], InferenceBackend]] = {
    "fake": _build_fake,
    "vllm": _build_vllm,
    "bedrock": _build_bedrock,
}


def build_backend(settings: ServingSettings, clock: Clock) -> InferenceBackend:
    builder = BACKEND_BUILDERS.get(settings.inference_backend)
    if builder is None:
        raise SettingsError(
            f"{env_name('inference_backend')}={settings.inference_backend} has no "
            f"registered backend builder; registered: {', '.join(sorted(BACKEND_BUILDERS))}"
        )
    return builder(settings, clock)


def build_actuator(
    settings: ServingSettings, stream: TextIO, clock: Clock | None = None
) -> ScaleActuator:
    """Build the configured actuator. Only dry_run uses stream and clock."""
    if settings.autoscaler_actuator == "dry_run":
        return DryRunActuator(stream, clock=clock)
    if settings.autoscaler_actuator == "asg" and settings.asg_name:
        with _client_settings(env_name("aws_region")):
            client = autoscaling_client(settings.aws_region)
        return AsgActuator(settings.asg_name, client)
    # ServingSettings' validator already requires the name when LAB_AUTOSCALER_ACTUATOR=asg.
    raise SettingsError(
        f"cannot build an actuator for {env_name('autoscaler_actuator')}="
        f"{settings.autoscaler_actuator}; asg requires {env_name('asg_name')}"
    )


def build_scale_policy(settings: ServingSettings, clock: Clock) -> ScalePolicy:
    return ScalePolicy(
        target_backlog_per_replica=settings.autoscaler_target_backlog,
        kv_high=settings.autoscaler_kv_high,
        kv_low=settings.autoscaler_kv_low,
        min_replicas=settings.autoscaler_min_replicas,
        max_replicas=settings.autoscaler_max_replicas,
        scale_down_cooldown_s=settings.autoscaler_cooldown_s,
        clock=clock,
    )


def build_queue(settings: ServingSettings, clock: Clock) -> Queue:
    if settings.queue_backend == "memory":
        return InMemoryQueue(clock=clock.now)
    if settings.queue_backend == "sqs" and settings.job_queue_url:
        with _client_settings("QUEUE_ENDPOINT", env_name("aws_region")):
            client = sqs_client(settings)
        return SqsQueue(settings.job_queue_url, client)
    raise SettingsError(f"cannot build a queue for {env_name('queue_backend')}")


def build_object_store(settings: ServingSettings) -> ObjectStore:
    if settings.object_store_backend == "memory":
        return InMemoryObjectStore()
    if settings.object_store_backend == "s3" and settings.results_bucket:
        with _client_settings("S3_ENDPOINT", env_name("aws_region")):
            client = s3_client(settings)
        return S3ObjectStore(settings.results_bucket, client)
    raise SettingsError(f"cannot build an object store for {env_name('object_store_backend')}")


def build_worker(
    settings: ServingSettings,
    backend: InferenceBackend,
    clock: Clock,
    registry: CollectorRegistry,
    *,
    tracer: trace.Tracer | None = None,
) -> Worker:
    """A worker on the configured queue and store. It registers its metric on registry."""
    return Worker(
        build_queue(settings, clock),
        JobStore(build_object_store(settings)),
        backend,
        clock,
        registry,
        tracer=tracer,
    )


def build_app(
    settings: ServingSettings,
    clock: Clock | None = None,
    *,
    tracer: trace.Tracer | None = None,
) -> FastAPI:
    """The admission service's app, with its own parts and its own metrics registry.

    The quota file is read here, once, before anything else is built. A configuration that
    can't work raises SettingsError.
    """
    if clock is None:
        clock = SystemClock()
    # Not a truth test: an empty LAB_QUOTA_FILE is an error, not a service without quotas.
    quotas = None
    if settings.quota_file is not None:
        quotas = QuotaBook.from_toml(settings.quota_file, clock)
    backend = build_backend(settings, clock)
    policy = policy_from_settings(settings, backend, clock)
    jobs = Jobs(JobStore(build_object_store(settings)), build_queue(settings, clock))
    return create_app(
        settings,
        backend,
        policy,
        clock,
        CollectorRegistry(),
        quotas=quotas,
        jobs=jobs,
        tracer=tracer,
    )

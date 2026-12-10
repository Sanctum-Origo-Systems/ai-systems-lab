"""The composition root: the one place that turns ServingSettings into objects.

Services call these builders at startup and pass the results down, so business
code never reads the environment or picks an adapter itself. Building the SQS
and S3 adapters creates boto3 clients, which make no network call until used.
"""

from collections.abc import Callable

from labkit.objectstore import InMemoryObjectStore, ObjectStore
from labkit.objectstore_s3 import S3ObjectStore, s3_client
from labkit.queue import InMemoryQueue, Queue
from labkit.queue_sqs import SqsQueue, sqs_client
from labkit.settings import SettingsError

from lab_serving.backends.base import InferenceBackend
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import Clock
from lab_serving.settings import ServingSettings, env_name
from lab_serving.sim.engine import SimConfig, kv_bytes_per_token

# Qwen2.5-7B: 28 layers, 4 KV heads, head_dim 128, fp16 cache.
FAKE_KV_BYTES_PER_TOKEN = kv_bytes_per_token(layers=28, kv_heads=4, head_dim=128)


def _build_fake(settings: ServingSettings, clock: Clock) -> InferenceBackend:
    config = SimConfig(
        kv_bytes_per_token=FAKE_KV_BYTES_PER_TOKEN,
        kv_budget_bytes=settings.fake_kv_budget_tokens * FAKE_KV_BYTES_PER_TOKEN,
        max_num_seqs=settings.fake_max_num_seqs,
    )
    return FakeBackend(config, clock, step_seconds=settings.fake_step_ms / 1000)


BACKEND_BUILDERS: dict[str, Callable[[ServingSettings, Clock], InferenceBackend]] = {
    "fake": _build_fake,
}


def build_backend(settings: ServingSettings, clock: Clock) -> InferenceBackend:
    builder = BACKEND_BUILDERS.get(settings.inference_backend)
    if builder is None:
        raise SettingsError(
            f"{env_name('inference_backend')}={settings.inference_backend} has no "
            f"registered backend builder; registered: {', '.join(sorted(BACKEND_BUILDERS))}"
        )
    return builder(settings, clock)


def build_queue(settings: ServingSettings, clock: Clock) -> Queue:
    if settings.queue_backend == "memory":
        return InMemoryQueue(clock=clock.now)
    if settings.queue_backend == "sqs" and settings.job_queue_url:
        return SqsQueue(settings.job_queue_url, sqs_client(settings))
    raise SettingsError(f"cannot build a queue for {env_name('queue_backend')}")


def build_object_store(settings: ServingSettings) -> ObjectStore:
    if settings.object_store_backend == "memory":
        return InMemoryObjectStore()
    if settings.object_store_backend == "s3" and settings.results_bucket:
        return S3ObjectStore(settings.results_bucket, s3_client(settings))
    raise SettingsError(f"cannot build an object store for {env_name('object_store_backend')}")

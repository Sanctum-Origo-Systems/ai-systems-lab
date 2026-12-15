"""Configuration for every 01 service, read from LAB_* environment variables.

ServingSettings names which backend, admission policy, queue, object store and
autoscaler actuator a service runs with. Choosing a non-default adapter makes its
location variable required, and a minimum must not be above its maximum. The model
validator raises SettingsError naming the variables, so a bad combination fails at
startup rather than on first use.
lab_serving.composition turns these settings into objects.
"""

from typing import Literal, Self

from labkit.settings import ENV_PREFIX, LabSettings, SettingsError
from pydantic import Field, model_validator

# (selector field, value that needs a location, field that holds the location)
_REQUIRED_WHEN = (
    ("inference_backend", "vllm", "vllm_base_url"),
    ("inference_backend", "vllm", "vllm_model"),
    ("inference_backend", "bedrock", "bedrock_model_id"),
    ("queue_backend", "sqs", "job_queue_url"),
    ("object_store_backend", "s3", "results_bucket"),
    ("autoscaler_actuator", "asg", "asg_name"),
)

# (field, field it must not be above)
_NOT_ABOVE = (
    ("autoscaler_kv_low", "autoscaler_kv_high"),
    ("autoscaler_min_replicas", "autoscaler_max_replicas"),
)


def env_name(field: str) -> str:
    """The environment variable a ServingSettings field is read from."""
    return f"{ENV_PREFIX}{field}".upper()


class ServingSettings(LabSettings):
    # Each entrypoint sets its own name through LAB_SERVICE_NAME.
    service_name: str = "lab-serving"

    inference_backend: Literal["fake", "vllm", "bedrock"] = "fake"
    admission_policy: Literal["engine_metrics", "token_budget", "off"] = "token_budget"
    queue_backend: Literal["memory", "sqs"] = "memory"
    object_store_backend: Literal["memory", "s3"] = "memory"
    autoscaler_actuator: Literal["dry_run", "asg"] = "dry_run"

    # Admission and dispatch tuning, read by the admission policies and the dispatcher.
    admission_max_waiting: int = Field(default=4, ge=1)
    admission_max_kv_usage: float = Field(default=0.9, gt=0, le=1)
    admission_retry_after_s: int = Field(default=1, ge=0)
    engine_max_num_seqs: int = Field(
        default=8,
        ge=1,
        description=(
            "Requests the engine runs at once, which engine_metrics admits on top of "
            "admission_max_waiting. Must match vLLM's --max-num-seqs."
        ),
    )
    token_budget_tokens: int = Field(default=32_768, ge=1)
    token_budget_concurrency: int = Field(default=32, ge=1)
    dispatch_concurrency: int = Field(default=16, ge=1)
    quota_file: str | None = None

    # How long the worker waits when there is no job, or no healthy backend to run it on.
    worker_idle_s: float = Field(default=1, gt=0, allow_inf_nan=False)

    # The autoscaler's loop, and the ScalePolicy it asks at every tick.
    autoscaler_interval_s: float = Field(default=15, gt=0, allow_inf_nan=False)
    autoscaler_target_backlog: float = Field(default=4, gt=0, allow_inf_nan=False)
    autoscaler_kv_high: float = Field(default=0.8, gt=0, le=1)
    # Not 0: the policy scales down only while cache use is below it, so 0 would keep a
    # paid server running for good.
    autoscaler_kv_low: float = Field(default=0.3, gt=0, le=1)
    autoscaler_min_replicas: int = Field(default=0, ge=0)
    autoscaler_max_replicas: int = Field(default=1, ge=0)
    autoscaler_cooldown_s: float = Field(default=300, ge=0, allow_inf_nan=False)

    # Off by default so prompts and outputs never reach the logs.
    log_payloads: bool = False
    http_host: str = "127.0.0.1"
    http_port: int = Field(default=8080, ge=1, le=65535)
    # The default token budget is about 128 KiB of English text, and JSON can escape one
    # character as six bytes, so 1 MiB leaves room for any prompt the budget could admit.
    max_request_bytes: int = Field(default=1_048_576, ge=1)

    # Required only by the adapter that names them; see _REQUIRED_WHEN.
    vllm_base_url: str | None = None
    # vLLM's --served-model-name, sent as `model` in every request.
    vllm_model: str | None = None
    bedrock_model_id: str | None = None
    job_queue_url: str | None = None
    results_bucket: str | None = None
    asg_name: str | None = None

    vllm_max_model_len: int = Field(
        default=8192,
        ge=1,
        description=(
            "Context window the vllm backend reports as max_context_tokens. "
            "Must match vLLM's --max-model-len."
        ),
    )

    bedrock_max_context_tokens: int = Field(
        default=8192,
        ge=1,
        description=(
            "Context window the bedrock backend reports as max_context_tokens. "
            "Must not exceed the window of the model LAB_BEDROCK_MODEL_ID names."
        ),
    )

    # Shape of the simulated engine behind the fake backend. Deliberately small, so
    # preemption and admission pressure show up in tests and demos.
    fake_max_num_seqs: int = Field(default=8, ge=1)
    fake_kv_budget_tokens: int = Field(default=4096, ge=0)
    fake_step_ms: int = Field(default=10, ge=0)

    @model_validator(mode="after")
    def _check_combinations(self) -> Self:
        problems = [
            f"{env_name(required)} is required when {env_name(selector)}={value}"
            for selector, value, required in _REQUIRED_WHEN
            if getattr(self, selector) == value and not getattr(self, required)
        ]
        problems += [
            f"{env_name(low)} must not be above {env_name(high)}"
            for low, high in _NOT_ABOVE
            if getattr(self, low) > getattr(self, high)
        ]
        if problems:
            # SettingsError is not a ValueError, so pydantic lets it through unwrapped.
            raise SettingsError("invalid settings: " + "; ".join(problems))
        return self

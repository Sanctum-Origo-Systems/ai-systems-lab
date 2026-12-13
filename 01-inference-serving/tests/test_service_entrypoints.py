"""The worker and autoscaler loops on one virtual clock, their health servers and their mains.

A loop gets a LoopClock, which runs one step of the test each time the loop starts to wait
and sets the stop event once the steps have run out. So a test says what changes between two
passes, and no test waits in real time.
"""

import asyncio
import dataclasses
import http.client
import io
import json
import logging
import os
import signal
import socket

import pytest
from lab_serving.autoscaler import __main__ as autoscaler_main
from lab_serving.autoscaler import service as autoscaler_service
from lab_serving.autoscaler.actuator import DryRunActuator
from lab_serving.autoscaler.policy import Signals
from lab_serving.backends.base import EngineMetrics, GenerateRequest
from lab_serving.backends.fake import FakeBackend
from lab_serving.clock import VirtualClock
from lab_serving.composition import build_scale_policy
from lab_serving.jobs.store import JobStore
from lab_serving.settings import ServingSettings
from lab_serving.sim.engine import SimConfig
from lab_serving.worker import __main__ as worker_main
from lab_serving.worker import service as worker_service
from lab_serving.worker.worker import Worker
from labkit import health
from labkit.health import HealthChecks, HealthServer
from labkit.metrics import render
from labkit.objectstore import InMemoryObjectStore
from labkit.queue import InMemoryQueue
from labkit.settings import SettingsError, load_settings
from prometheus_client import CollectorRegistry

pytestmark = pytest.mark.anyio

START = 1_700_000_000.0
LEAK = "fictitious secret detail"
RUNNING = "requests still running"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith(("LAB_", "AWS_")):
            monkeypatch.delenv(name)
    for name in ("QUEUE_ENDPOINT", "S3_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    # Keep real ~/.aws files out, and stop botocore probing EC2 metadata for credentials.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


class LoopClock:
    """Runs the next step whenever the loop starts to wait, and stops it after the last."""

    def __init__(self, clock, stop, steps):
        self._clock = clock
        self._stop = stop
        self._steps = list(steps)
        self.waits = []

    def now(self):
        return self._clock.now()

    async def sleep(self, seconds):
        self.waits.append(seconds)
        if self._steps:
            self._steps.pop(0)()
        else:
            self._stop.set()
        await self._clock.sleep(seconds)


def nothing():
    """A step that changes nothing."""


def fake_backend(clock):
    """The fake backend at one token a second, with room for 1024 tokens."""
    return FakeBackend(
        SimConfig(kv_bytes_per_token=1, kv_budget_bytes=1024), clock, step_seconds=1.0
    )


async def call_directly(function, *args):
    """For run_blocking, because real threads and a VirtualClock don't mix."""
    return function(*args)


def get(port, path):
    """The status and body of one GET. http.client uses no proxy and raises for no status."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


def error_types(caplog, logger):
    return [
        record.error_type
        for record in caplog.records
        if record.name == logger and record.levelname == "WARNING"
    ]


# --- settings ---


def test_the_defaults():
    settings = load_settings(ServingSettings)
    assert settings.worker_idle_s == 1
    assert settings.autoscaler_interval_s == 15
    assert settings.autoscaler_target_backlog == 4
    assert settings.autoscaler_kv_high == 0.8
    assert settings.autoscaler_kv_low == 0.3
    assert settings.autoscaler_min_replicas == 0
    assert settings.autoscaler_max_replicas == 1
    assert settings.autoscaler_cooldown_s == 300


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("LAB_WORKER_IDLE_S", "0"),
        ("LAB_WORKER_IDLE_S", "inf"),
        ("LAB_AUTOSCALER_INTERVAL_S", "0"),
        ("LAB_AUTOSCALER_INTERVAL_S", "nan"),
        ("LAB_AUTOSCALER_TARGET_BACKLOG", "0"),
        ("LAB_AUTOSCALER_TARGET_BACKLOG", "inf"),
        ("LAB_AUTOSCALER_KV_HIGH", "0"),
        ("LAB_AUTOSCALER_KV_HIGH", "1.1"),
        ("LAB_AUTOSCALER_KV_LOW", "0"),
        ("LAB_AUTOSCALER_KV_LOW", "1.1"),
        ("LAB_AUTOSCALER_MIN_REPLICAS", "-1"),
        ("LAB_AUTOSCALER_MAX_REPLICAS", "-1"),
        ("LAB_AUTOSCALER_COOLDOWN_S", "-1"),
        ("LAB_AUTOSCALER_COOLDOWN_S", "inf"),
    ],
)
def test_a_value_out_of_range_names_its_variable(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(SettingsError, match=variable):
        load_settings(ServingSettings)


@pytest.mark.parametrize("field", ["autoscaler_max_replicas", "autoscaler_cooldown_s"])
def test_zero_is_allowed_where_it_means_off(monkeypatch, field):
    """No GPU server at all, and no wait before scaling down."""
    monkeypatch.setenv(f"LAB_{field}".upper(), "0")
    assert getattr(load_settings(ServingSettings), field) == 0


@pytest.mark.parametrize(
    ("low", "high", "above", "equal"),
    [
        ("LAB_AUTOSCALER_KV_LOW", "LAB_AUTOSCALER_KV_HIGH", "0.6", "0.5"),
        ("LAB_AUTOSCALER_MIN_REPLICAS", "LAB_AUTOSCALER_MAX_REPLICAS", "3", "2"),
    ],
)
def test_a_minimum_must_not_be_above_its_maximum(monkeypatch, low, high, above, equal):
    monkeypatch.setenv(high, equal)
    monkeypatch.setenv(low, equal)
    load_settings(ServingSettings)

    monkeypatch.setenv(low, above)
    with pytest.raises(SettingsError, match=f"{low} must not be above {high}"):
        load_settings(ServingSettings)


def test_the_policy_is_built_from_the_settings():
    clock = VirtualClock(start=START)
    settings = ServingSettings(
        autoscaler_target_backlog=2,
        autoscaler_kv_high=0.5,
        autoscaler_kv_low=0.4,
        autoscaler_min_replicas=1,
        autoscaler_max_replicas=6,
        autoscaler_cooldown_s=20,
    )
    policy = build_scale_policy(settings, clock)

    def desired(current, *, depth=0, kv=0.0):
        return policy.decide(Signals(depth, 0, kv, current)).desired

    assert desired(0) == 1  # the minimum
    assert desired(1, depth=10) == 5  # 10 jobs at 2 a replica
    assert desired(1, depth=100) == 6  # the maximum
    assert desired(2, kv=0.55) == 3  # above kv_high
    assert desired(2, kv=0.35) == 2  # below kv_low: the cooldown starts
    clock.advance(19)
    assert desired(2, kv=0.35) == 2
    clock.advance(1)
    assert desired(2, kv=0.35) == 1


# --- the worker's loop ---


class WorkerLab:
    """One worker's queue, store and backend, with jobs numbered from 1."""

    def __init__(self):
        self.clock = VirtualClock(start=START)
        self.stop = asyncio.Event()
        self.queue = InMemoryQueue(clock=self.clock.now)
        self.store = JobStore(InMemoryObjectStore())
        self.backend = fake_backend(self.clock)
        self.registry = CollectorRegistry()
        self.checks = HealthChecks()
        self.worker = Worker(
            self.queue,
            self.store,
            self.backend,
            self.clock,
            self.registry,
            run_blocking=call_directly,
        )
        self.jobs = []

    def submit(self, count):
        for _ in range(count):
            job_id = f"{len(self.jobs) + 1:032x}"
            request = GenerateRequest(
                request_id="req-demo", prompt="fictitious prompt", max_tokens=2, prompt_tokens=6
            )
            self.store.create(job_id, request)
            self.queue.send(json.dumps({"job_id": job_id}))
            self.jobs.append(job_id)

    @property
    def statuses(self):
        return [self.store.status(job_id) for job_id in self.jobs]

    @property
    def untouched(self):
        """The queue's depth and the receive count of each message in it."""
        counts = [entry.receive_count for entry in self.queue._entries.values()]
        return self.queue.approximate_depth(), counts

    async def run(self, *steps, idle_s=1):
        """Run the loop through the steps. Returns how long it meant to wait each time."""
        clock = LoopClock(self.clock, self.stop, steps)
        settings = ServingSettings(worker_idle_s=idle_s)
        async with asyncio.timeout(5):
            await worker_service.run(
                settings, self.worker, self.backend, clock, self.stop, self.checks
            )
        return clock.waits


@pytest.fixture
def lab():
    return WorkerLab()


async def test_the_worker_finishes_every_queued_job_before_it_idles(lab):
    lab.submit(3)
    assert await lab.run(idle_s=2.5) == [2.5]
    assert lab.statuses == ["done"] * 3


async def test_a_job_that_arrives_while_the_worker_idles_is_run(lab):
    assert await lab.run(nothing, lambda: lab.submit(1)) == [1, 1, 1]
    assert lab.statuses == ["done"]


async def test_the_stop_event_ends_the_idling_at_once(lab):
    await lab.run(idle_s=1000)
    assert lab.clock.now() == START


async def test_a_stop_during_a_job_finishes_it_and_receives_no_other(lab):
    lab.submit(2)
    stream = lab.backend.stream

    def stop_then_stream(request):
        lab.stop.set()
        return stream(request)

    lab.backend.stream = stop_then_stream
    assert await lab.run() == []
    assert lab.statuses == ["done", "queued"]
    assert lab.untouched == (1, [0])


async def test_a_stop_during_the_health_check_receives_nothing(lab):
    lab.submit(1)

    async def stop_then_answer():
        lab.stop.set()
        return True

    lab.backend.health = stop_then_answer
    await lab.run()
    assert lab.untouched == (1, [0])


async def test_a_stop_does_not_wait_for_a_backend_that_never_answers(lab):
    lab.submit(1)

    async def stop_then_hang():
        lab.stop.set()
        await asyncio.Event().wait()

    lab.backend.health = stop_then_hang
    await lab.run()
    assert lab.untouched == (1, [0])


@pytest.mark.parametrize("problem", ["unhealthy", "raises"])
async def test_nothing_is_received_until_the_backend_is_healthy(lab, problem, caplog):
    lab.submit(3)
    healthy = lab.backend.health

    async def sick():
        if problem == "raises":
            raise RuntimeError(LEAK)
        return False

    lab.backend.health = sick
    seen = []

    def look():
        seen.append(lab.untouched)

    def recover():
        look()
        lab.backend.health = healthy

    assert await lab.run(look, look, recover) == [1, 1, 1, 1]
    assert seen == [(3, [0, 0, 0])] * 3
    assert lab.statuses == ["done"] * 3
    expected = ["RuntimeError"] * 3 if problem == "raises" else []
    assert error_types(caplog, "lab_serving.worker") == expected


async def test_a_run_once_that_raises_is_logged_by_type_and_the_loop_goes_on(lab, caplog):
    lab.submit(1)
    receive = lab.queue.receive

    def fail_once(*args):
        lab.queue.receive = receive
        raise RuntimeError(LEAK)

    lab.queue.receive = fail_once
    assert await lab.run(nothing) == [1, 1]
    assert lab.statuses == ["done"]
    assert error_types(caplog, "lab_serving.worker") == ["RuntimeError"]
    assert LEAK not in caplog.text


# --- the autoscaler's loop ---


class AutoscalerLab:
    """One autoscaler with a dry-run actuator. By default: every 15 s, cooldown 60 s."""

    def __init__(self):
        self.clock = VirtualClock(start=START)
        self.stop = asyncio.Event()
        self.queue = InMemoryQueue(clock=self.clock.now)
        self.backend = fake_backend(self.clock)
        self.stream = io.StringIO()
        self.actuator = DryRunActuator(self.stream, clock=self.clock)
        self.checks = HealthChecks()
        self.blocking_calls = []
        self.readiness = []
        self.waits = []

    def send(self, count=1):
        for _ in range(count):
            self.queue.send("a fictitious job")

    def drain(self):
        for message in self.queue.receive(max_messages=100):
            self.queue.delete(message.receipt)

    async def run_blocking(self, function, *args):
        self.blocking_calls.append(function.__name__)
        return function(*args)

    async def run(self, *steps, **overrides):
        """Run one tick, then one more after each step."""
        values = {"autoscaler_interval_s": 15, "autoscaler_cooldown_s": 60} | overrides
        settings = ServingSettings(**values)
        clock = LoopClock(self.clock, self.stop, steps)
        async with asyncio.timeout(5):
            await autoscaler_service.run(
                settings,
                self.queue,
                self.backend,
                build_scale_policy(settings, self.clock),
                self.actuator,
                clock,
                self.stop,
                self.checks,
                run_blocking=self.run_blocking,
            )
        self.waits = clock.waits

    def look(self):
        """A step that keeps the status /readyz would answer with."""
        self.readiness.append(self.checks.ready()[0])

    @property
    def decisions(self):
        """(seconds since the start, desired count) of each decision written."""
        return [(line["ts"] - START, line["desired"]) for line in self._lines]

    @property
    def reasons(self):
        return [line["reason"] for line in self._lines]

    @property
    def _lines(self):
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]


@pytest.fixture
def scaler():
    return AutoscalerLab()


async def test_a_growing_queue_scales_up_in_dry_run(scaler):
    await scaler.run(
        lambda: scaler.send(1),
        lambda: scaler.send(9),
        lambda: scaler.send(90),
        autoscaler_max_replicas=5,
    )
    # From 0 to 1, then 10 jobs at 4 a replica, then the maximum.
    assert scaler.decisions == [(0, 0), (15, 1), (30, 3), (45, 5)]
    assert "scale from zero" in scaler.reasons[1]
    assert scaler.waits == [15] * 4
    # Both may block, so neither is called on the event loop.
    assert scaler.blocking_calls == ["approximate_depth", "set_desired"] * 4


async def test_it_ticks_at_the_configured_interval(scaler):
    await scaler.run(nothing, autoscaler_interval_s=7)
    assert scaler.waits == [7, 7]
    assert scaler.decisions == [(0, 0), (7, 0)]


async def test_it_goes_back_to_0_once_the_queue_was_empty_for_the_cooldown(scaler):
    await scaler.run(scaler.send, scaler.drain, *[nothing] * 5)
    assert scaler.decisions == [
        *[(0, 0), (15, 1)],
        *[(30, 1), (45, 1), (60, 1), (75, 1)],
        *[(90, 0), (105, 0)],
    ]


async def test_it_starts_by_setting_the_minimum(scaler):
    await scaler.run(autoscaler_min_replicas=2, autoscaler_max_replicas=3)
    assert scaler.decisions == [(0, 2)]


async def test_a_running_request_holds_off_the_scale_down_to_0(scaler):
    def drain_and_run():
        scaler.drain()
        scaler.backend.sim.add("running", prompt_tokens=6, max_tokens=50)
        scaler.backend.sim.step()

    await scaler.run(
        scaler.send,
        drain_and_run,
        *[nothing] * 4,
        lambda: scaler.backend.sim.abort("running"),
        *[nothing] * 3,
    )
    assert scaler.decisions[-5:] == [(90, 1), (105, 1), (120, 1), (135, 1), (150, 0)]
    assert scaler.reasons.count(RUNNING) == 1
    assert scaler.reasons[-5] == RUNNING


async def test_at_0_replicas_the_engine_is_never_asked(scaler):
    asked = []

    async def unreachable():
        asked.append(scaler.clock.now())

    scaler.backend.engine_metrics = unreachable
    await scaler.run(*[scaler.look] * 3)
    assert asked == []
    assert scaler.readiness == [200] * 3


@pytest.mark.parametrize("problem", ["no metrics", "raises"])
async def test_an_unreadable_engine_is_not_ready_and_still_scaled_away(scaler, problem, caplog):
    async def unreadable():
        if problem == "raises":
            raise RuntimeError(LEAK)

    scaler.backend.engine_metrics = unreadable

    def look_and_send():
        scaler.look()
        scaler.send()

    def look_and_drain():
        scaler.look()
        scaler.drain()

    await scaler.run(look_and_send, look_and_drain, *[scaler.look] * 6)
    assert scaler.decisions[1:] == [
        *[(15, 1), (30, 1), (45, 1), (60, 1), (75, 1)],
        *[(90, 0), (105, 0), (120, 0)],
    ]
    # Unready from the first tick that needed the engine until the first that didn't.
    assert scaler.readiness == [200, 200, *[503] * 5, 200]
    expected = ["RuntimeError"] * 5 if problem == "raises" else []
    assert error_types(caplog, "lab_serving.autoscaler") == expected
    assert LEAK not in caplog.text


async def test_a_backend_without_engine_metrics_scales_on_the_queue_alone(scaler):
    scaler.backend.capabilities = dataclasses.replace(
        scaler.backend.capabilities, engine_metrics=False
    )
    asked = []

    async def unsupported():
        asked.append(scaler.clock.now())

    scaler.backend.engine_metrics = unsupported
    await scaler.run(scaler.send, scaler.drain, *[scaler.look] * 4)
    assert scaler.decisions[-1] == (90, 0)
    assert scaler.readiness == [200] * 4
    assert asked == []


async def test_the_engines_waiting_requests_and_cache_use_reach_the_policy(scaler):
    metrics = EngineMetrics(
        num_requests_running=1, num_requests_waiting=9, kv_cache_usage=0.0, num_preemptions=0
    )

    async def loaded():
        return metrics

    def fill_the_cache():
        nonlocal metrics
        metrics = dataclasses.replace(metrics, num_requests_waiting=0, kv_cache_usage=0.9)

    scaler.backend.engine_metrics = loaded
    await scaler.run(fill_the_cache, autoscaler_min_replicas=1, autoscaler_max_replicas=9)
    # 9 waiting at 4 a replica, then one more replica for the cache.
    assert scaler.decisions == [(0, 3), (15, 4)]


async def test_a_failed_queue_read_skips_the_tick(scaler, caplog):
    depth = scaler.queue.approximate_depth

    def approximate_depth():
        raise RuntimeError(LEAK)

    def fail():
        scaler.look()
        scaler.queue.approximate_depth = approximate_depth

    def recover():
        scaler.look()
        scaler.queue.approximate_depth = depth

    await scaler.run(fail, recover, scaler.look)
    assert scaler.decisions == [(0, 0), (30, 0), (45, 0)]
    assert scaler.readiness == [200, 503, 200]
    assert error_types(caplog, "lab_serving.autoscaler") == ["RuntimeError"]
    assert LEAK not in caplog.text


class FailingActuator:
    """Raises at the given times, in seconds since the start, and keeps every call."""

    def __init__(self, clock, *fail_at):
        self._clock = clock
        self._fail_at = fail_at
        self.calls = []

    def set_desired(self, n, reason):
        at = self._clock.now() - START
        self.calls.append((at, n))
        if at in self._fail_at:
            raise RuntimeError(LEAK)


async def test_a_failed_scale_up_is_tried_again_at_the_next_tick(scaler, caplog):
    scaler.actuator = FailingActuator(scaler.clock, 15)
    asked = []
    engine_metrics = scaler.backend.engine_metrics

    async def recorded():
        asked.append(scaler.clock.now() - START)
        return await engine_metrics()

    scaler.backend.engine_metrics = recorded
    await scaler.run(scaler.send, nothing, nothing)
    assert scaler.actuator.calls == [(0, 0), (15, 1), (30, 1), (45, 1)]
    # The count stayed 0 until the call at 30 went through.
    assert asked == [45]
    assert error_types(caplog, "lab_serving.autoscaler") == ["RuntimeError"]
    assert LEAK not in caplog.text


async def test_a_failed_scale_down_is_tried_again_at_the_next_tick(scaler):
    scaler.actuator = FailingActuator(scaler.clock, 90, 105)
    await scaler.run(scaler.send, scaler.drain, *[nothing] * 6)
    # Not one more cooldown later.
    assert scaler.actuator.calls[-4:] == [(75, 1), (90, 0), (105, 0), (120, 0)]


async def test_a_job_that_arrives_after_a_failed_scale_down_keeps_the_replica(scaler):
    scaler.actuator = FailingActuator(scaler.clock, 90)
    await scaler.run(scaler.send, scaler.drain, *[nothing] * 4, scaler.send)
    assert scaler.actuator.calls[-2:] == [(90, 0), (105, 1)]


async def test_a_stop_during_the_engine_read_decides_nothing(scaler):
    async def stop_then_hang():
        scaler.stop.set()
        await asyncio.Event().wait()

    scaler.backend.engine_metrics = stop_then_hang
    await scaler.run(autoscaler_min_replicas=1)
    assert scaler.decisions == []


# --- the health servers ---


@pytest.mark.parametrize("problem", [None, "unhealthy", "raises", "hangs"])
async def test_the_workers_health_server(lab, problem, monkeypatch):
    assert worker_service.CHECK_TIMEOUT_S == 2
    cancelled = asyncio.Event()

    async def sick():
        if problem == "raises":
            raise RuntimeError(LEAK)
        if problem == "hangs":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return False

    if problem is not None:
        lab.backend.health = sick
    if problem == "hangs":
        monkeypatch.setattr(worker_service, "CHECK_TIMEOUT_S", 0.01)

    with HealthServer(lab.checks, lambda: render(lab.registry)) as server:
        host, port = server.server_address[:2]
        loop = asyncio.create_task(
            worker_service.run(
                ServingSettings(), lab.worker, lab.backend, lab.clock, lab.stop, lab.checks
            )
        )
        await asyncio.sleep(0)  # Lets the loop add its check.
        async with asyncio.timeout(10):
            live = await asyncio.to_thread(get, port, "/healthz")
            metrics = await asyncio.to_thread(get, port, "/metrics")
            ready = await asyncio.to_thread(get, port, "/readyz")
            if problem == "hangs":
                await cancelled.wait()
            lab.stop.set()
            await loop

    assert host == "127.0.0.1"
    assert live[0] == 200
    assert metrics[0] == 200
    assert "lab_worker_duplicate_executions_total" in metrics[1]
    if problem is None:
        assert (ready[0], json.loads(ready[1])["checks"]) == (200, {"backend": "ok"})
    else:
        assert (ready[0], json.loads(ready[1])["checks"]) == (503, {"backend": "fail"})


async def test_the_autoscalers_health_server(scaler):
    async def unreadable():
        return None

    scaler.backend.engine_metrics = unreadable
    with HealthServer(scaler.checks, lambda: render(CollectorRegistry())) as server:
        host, port = server.server_address[:2]
        replies = {}

        def probe():
            # The signals check needs nothing from the event loop, so this may block it.
            for path in ("/healthz", "/metrics", "/readyz"):
                replies[path] = get(port, path)

        await scaler.run(probe, autoscaler_min_replicas=1)

    assert host == "127.0.0.1"
    assert replies["/healthz"][0] == 200
    assert replies["/metrics"] == (200, "")
    assert replies["/readyz"][0] == 503
    assert json.loads(replies["/readyz"][1])["checks"] == {"signals": "fail"}


# --- main ---

SERVICES = [
    pytest.param(worker_main, worker_service, id="worker"),
    pytest.param(autoscaler_main, autoscaler_service, id="autoscaler"),
]


@pytest.fixture
def process_state():
    """Put the root logger and the signal handlers back, since main() changes both.

    Until main() installs its own handlers the signals are ignored, so a missing handler
    fails the test instead of killing pytest.
    """
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    signals = {
        signum: signal.signal(signum, signal.SIG_IGN) for signum in (signal.SIGTERM, signal.SIGINT)
    }
    yield
    for signum, handler in signals.items():
        signal.signal(signum, handler)
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def port(monkeypatch, process_state):
    """A free port, which LAB_METRICS_PORT names. The setting doesn't accept 0."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        number = probe.getsockname()[1]
    monkeypatch.setenv("LAB_METRICS_PORT", str(number))
    return number


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize(("entrypoint", "service"), SERVICES)
def test_main_serves_health_and_stops_on_a_signal(monkeypatch, port, entrypoint, service, signum):
    monkeypatch.setenv("LAB_METRICS_BIND", "localhost")
    bound = []
    replies = {}

    class RecordingServer(HealthServer):
        def __init__(self, checks, metrics_renderer, host, port):
            bound.append((host, port))
            super().__init__(checks, metrics_renderer, host, port)

    async def loop(*args, **kwargs):
        [stop_event] = [arg for arg in args if isinstance(arg, asyncio.Event)]
        async with asyncio.timeout(5):
            for path in ("/healthz", "/metrics", "/readyz"):
                replies[path] = (await asyncio.to_thread(get, port, path))[0]
            assert not stop_event.is_set()
            os.kill(os.getpid(), signum)
            await stop_event.wait()

    monkeypatch.setattr(health, "HealthServer", RecordingServer)
    monkeypatch.setattr(service, "run", loop)

    assert entrypoint.main() == 0
    assert bound == [("localhost", port)]
    # Not ready before the loop has added its own check.
    assert replies == {"/healthz": 200, "/metrics": 200, "/readyz": 503}
    with pytest.raises(ConnectionRefusedError):
        get(port, "/healthz")


@pytest.mark.parametrize(("entrypoint", "service"), SERVICES)
def test_main_runs_the_real_loop_until_sigterm(monkeypatch, port, entrypoint, service, capsys):
    """With the defaults. Nothing waits: the signal ends the first idle or interval."""
    run = service.run

    async def signalled(*args, **kwargs):
        async with asyncio.timeout(5):
            loop = asyncio.create_task(run(*args, **kwargs))
            while (await asyncio.to_thread(get, port, "/readyz"))[0] != 200:
                assert not loop.done()
            os.kill(os.getpid(), signal.SIGTERM)
            await loop

    monkeypatch.setattr(service, "run", signalled)

    assert entrypoint.main() == 0
    written = capsys.readouterr().out.splitlines()
    if entrypoint is autoscaler_main:
        assert [json.loads(line)["desired"] for line in written] == [0]
    else:
        assert written == []


@pytest.mark.parametrize(("entrypoint", "service"), SERVICES)
def test_main_logs_json_under_the_services_name(monkeypatch, port, entrypoint, service, capsys):
    monkeypatch.setenv("LAB_SERVICE_NAME", "demo-service")

    async def loop(*args, **kwargs):
        logging.getLogger("lab_serving").info("loop started")

    monkeypatch.setattr(service, "run", loop)

    assert entrypoint.main() == 0
    [line] = [
        json.loads(line) for line in capsys.readouterr().err.splitlines() if "loop started" in line
    ]
    assert (line["service"], line["msg"]) == ("demo-service", "loop started")


@pytest.mark.parametrize(
    ("entrypoint", "service", "environment", "named"),
    [
        (worker_main, worker_service, {"LAB_WORKER_IDLE_S": "0"}, "LAB_WORKER_IDLE_S"),
        (
            worker_main,
            worker_service,
            {
                "LAB_QUEUE_BACKEND": "sqs",
                "LAB_JOB_QUEUE_URL": "http://elasticmq.test:9324/000000000000/jobs",
                "QUEUE_ENDPOINT": "elasticmq.test:9324",
            },
            "QUEUE_ENDPOINT",
        ),
        (
            autoscaler_main,
            autoscaler_service,
            {"LAB_AUTOSCALER_MIN_REPLICAS": "2"},
            "LAB_AUTOSCALER_MIN_REPLICAS",
        ),
        (
            autoscaler_main,
            autoscaler_service,
            {
                "LAB_AUTOSCALER_ACTUATOR": "asg",
                "LAB_ASG_NAME": "lab-fictional-gpu",
                "LAB_AWS_REGION": "not a region",
            },
            "LAB_AWS_REGION",
        ),
    ],
    ids=["worker-value", "worker-adapter", "autoscaler-value", "autoscaler-adapter"],
)
def test_main_returns_2_on_a_bad_setting(
    monkeypatch, port, capsys, entrypoint, service, environment, named
):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    started = []

    async def loop(*args, **kwargs):
        started.append(args)

    monkeypatch.setattr(service, "run", loop)

    assert entrypoint.main() == 2
    assert named in capsys.readouterr().err
    assert started == []

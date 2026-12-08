import pytest
from botocore.stub import Stubber
from labkit.queue import InMemoryQueue, Queue
from labkit.queue_sqs import SqsQueue, sqs_client
from labkit.settings import LabSettings

LOCAL_ENDPOINT = "http://elasticmq.test:9324"
QUEUE_URL = f"{LOCAL_ENDPOINT}/000000000000/jobs"

AWS_ENV_VARS = (
    "AWS_ENDPOINT_URL",
    "AWS_ENDPOINT_URL_SQS",
    "AWS_DEFAULT_REGION",
    "AWS_REGION",
    "AWS_PROFILE",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_SESSION_TOKEN",
)


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def isolated_aws_env(monkeypatch, tmp_path):
    for name in AWS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Keep real ~/.aws files out, and stop botocore probing EC2 metadata for credentials.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-test-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-test-secret")


@pytest.fixture
def client(isolated_aws_env):
    settings = LabSettings(
        service_name="sqs-depth-test", aws_region="eu-west-1", queue_endpoint=LOCAL_ENDPOINT
    )
    return sqs_client(settings)


@pytest.fixture
def stubber(client):
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()


def test_in_memory_empty_queue_has_depth_zero(clock):
    queue: Queue = InMemoryQueue(clock=clock)

    assert queue.approximate_depth() == 0


def test_in_memory_depth_counts_sent_messages(clock):
    queue = InMemoryQueue(clock=clock)
    for body in ["A", "B", "C"]:
        queue.send(body)

    assert queue.approximate_depth() == 3


def test_in_memory_depth_excludes_in_flight_until_visibility_timeout(clock):
    queue = InMemoryQueue(clock=clock, visibility_timeout=10.0)
    for body in ["A", "B", "C"]:
        queue.send(body)

    queue.receive()
    assert queue.approximate_depth() == 2

    clock.now = 9.999
    assert queue.approximate_depth() == 2

    clock.now = 10.0
    assert queue.approximate_depth() == 3


def test_in_memory_depth_drops_deleted_message_for_good(clock):
    queue = InMemoryQueue(clock=clock, visibility_timeout=10.0)
    for body in ["A", "B", "C"]:
        queue.send(body)

    [message] = queue.receive()
    queue.delete(message.receipt)
    assert queue.approximate_depth() == 2

    clock.now = 100.0
    assert queue.approximate_depth() == 2


def test_sqs_depth_requests_approximate_number_of_messages(client, stubber):
    queue: Queue = SqsQueue(QUEUE_URL, client)
    stubber.add_response(
        "get_queue_attributes",
        {"Attributes": {"ApproximateNumberOfMessages": "7"}},
        {"QueueUrl": QUEUE_URL, "AttributeNames": ["ApproximateNumberOfMessages"]},
    )

    depth = queue.approximate_depth()

    assert depth == 7
    assert isinstance(depth, int)

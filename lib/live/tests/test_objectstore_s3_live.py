"""Live contract suite: S3ObjectStore against a real S3-compatible server.

Not part of the default run: it sits outside pytest's `testpaths`, so scripts/verify.sh
never collects it. Run it with `make test-s3-live`, which starts a throwaway server.

It never falls back to AWS. Without a loopback S3_ENDPOINT, every test fails.
"""

import ipaddress
import os
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from labkit.objectstore import ObjectNotFoundError, PreconditionFailedError
from labkit.objectstore_s3 import S3ObjectStore, s3_client
from labkit.settings import LabSettings

RACE_KEYS = 200
RACE_WRITERS = 32


def _is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(scope="session")
def endpoint() -> str:
    url = os.environ.get("S3_ENDPOINT", "")
    if not _is_loopback(url):
        pytest.fail(
            "S3_ENDPOINT must be a loopback IP URL such as http://127.0.0.1:57070; "
            "run `make test-s3-live`"
        )
    return url


@pytest.fixture(scope="session")
def credentials() -> tuple[str, str]:
    try:
        return os.environ["S3_LIVE_ACCESS_KEY"], os.environ["S3_LIVE_SECRET_KEY"]
    except KeyError as exc:
        pytest.fail(f"{exc.args[0]} is required; run `make test-s3-live`")


@pytest.fixture(scope="session")
def settings(endpoint: str) -> LabSettings:
    return LabSettings(service_name="s3-live", s3_endpoint=endpoint)


@pytest.fixture(scope="session")
def client(settings, credentials, tmp_path_factory) -> Iterator:
    # Build the client the way services do, with the developer's AWS config kept out.
    empty = tmp_path_factory.mktemp("aws")
    with pytest.MonkeyPatch.context() as mp:
        for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
            mp.delenv(name, raising=False)
        mp.setenv("AWS_CONFIG_FILE", str(empty / "config"))
        mp.setenv("AWS_SHARED_CREDENTIALS_FILE", str(empty / "credentials"))
        mp.setenv("AWS_ACCESS_KEY_ID", credentials[0])
        mp.setenv("AWS_SECRET_ACCESS_KEY", credentials[1])
        yield s3_client(settings)


@pytest.fixture
def bucket(client) -> Iterator[str]:
    name = f"live-{uuid.uuid4().hex[:16]}"
    client.create_bucket(Bucket=name)
    yield name
    store = S3ObjectStore(name, client)
    for key in store.list_keys():
        store.delete(key)
    client.delete_bucket(Bucket=name)


@pytest.fixture
def store(client, bucket) -> S3ObjectStore:
    return S3ObjectStore(bucket, client)


def test_put_get_exists_delete(store):
    store.put("results/a.json", b'{"ok": true}')
    assert store.get("results/a.json") == b'{"ok": true}'
    assert store.exists("results/a.json")
    store.delete("results/a.json")
    assert not store.exists("results/a.json")


def test_put_overwrites_without_the_condition(store):
    store.put("k", b"first")
    store.put("k", b"second")
    assert store.get("k") == b"second"


def test_empty_and_binary_bodies_round_trip(store):
    blob = bytes(range(256)) * 4096
    store.put("empty", b"")
    store.put("blob", blob)
    assert store.get("empty") == b""
    assert store.get("blob") == blob


def test_missing_key(store):
    with pytest.raises(ObjectNotFoundError):
        store.get("missing")
    assert not store.exists("missing")
    store.delete("missing")  # S3 deletes are idempotent


def test_list_keys_crosses_pages_and_honors_prefix(store):
    wanted = sorted(f"page/{i:04d}" for i in range(1005))  # S3 pages at 1000
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda key: store.put(key, b"x"), [*wanted, "other/1"]))
    assert store.list_keys("page/") == wanted
    assert store.list_keys() == sorted([*wanted, "other/1"])


def test_conditional_put_creates_then_refuses(store):
    store.put("job-1", b"winner", if_none_match=True)
    with pytest.raises(PreconditionFailedError):
        store.put("job-1", b"loser", if_none_match=True)
    assert store.get("job-1") == b"winner"


def test_conditional_put_works_again_after_delete(store):
    store.put("job-1", b"first", if_none_match=True)
    store.delete("job-1")
    store.put("job-1", b"second", if_none_match=True)
    assert store.get("job-1") == b"second"


def test_concurrent_conditional_puts_have_exactly_one_winner(settings, client, credentials, bucket):
    # The fenced result write depends on this: duplicate workers race on one key.
    config = Config(
        s3={"addressing_style": "path"},
        max_pool_connections=RACE_WRITERS,
        retries={"max_attempts": 1, "mode": "standard"},
    )
    racing = S3ObjectStore(
        bucket,
        boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            region_name=settings.aws_region,
            aws_access_key_id=credentials[0],
            aws_secret_access_key=credentials[1],
            config=config,
        ),
    )
    barrier = threading.Barrier(RACE_WRITERS)

    def attempt(key: str, writer: int) -> bytes | None:
        body = f"{key} written by {writer}".encode() * 64
        barrier.wait(timeout=30)
        try:
            racing.put(key, body, if_none_match=True)
        except PreconditionFailedError:
            return None
        return body

    bad = []
    with ThreadPoolExecutor(RACE_WRITERS) as pool:
        for n in range(RACE_KEYS):
            key = f"race/{n:04d}"
            results = list(pool.map(attempt, [key] * RACE_WRITERS, range(RACE_WRITERS)))
            winners = [body for body in results if body is not None]
            if len(winners) != 1 or racing.get(key) != winners[0]:
                bad.append((key, len(winners)))
    assert bad == []


def _client_with(settings: LabSettings, **kwargs):
    return boto3.client(
        "s3", endpoint_url=settings.s3_endpoint, region_name=settings.aws_region, **kwargs
    )


def _status(call) -> int:
    with pytest.raises(ClientError) as info:
        call()
    return info.value.response["ResponseMetadata"]["HTTPStatusCode"]


def test_wrong_secret_is_rejected(settings, credentials, store, bucket):
    store.put("private", b"data")
    wrong = _client_with(
        settings,
        aws_access_key_id=credentials[0],
        aws_secret_access_key="example-wrong-secret",
        config=Config(s3={"addressing_style": "path"}),
    )
    assert _status(lambda: wrong.get_object(Bucket=bucket, Key="private")) == 403
    assert _status(lambda: wrong.put_object(Bucket=bucket, Key="new", Body=b"x")) == 403
    assert not store.exists("new")


def test_unsigned_request_is_rejected(settings, store, bucket):
    store.put("private", b"data")
    anonymous = _client_with(
        settings, config=Config(signature_version=UNSIGNED, s3={"addressing_style": "path"})
    )
    assert _status(lambda: anonymous.get_object(Bucket=bucket, Key="private")) == 403
    assert _status(lambda: anonymous.put_object(Bucket=bucket, Key="new", Body=b"x")) == 403
    assert _status(lambda: anonymous.list_objects_v2(Bucket=bucket)) == 403
    assert not store.exists("new")

import ast
import importlib.util
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.stub import ANY, Stubber

HANDLER = Path(__file__).resolve().parent.parent / "handler.py"
_spec = importlib.util.spec_from_file_location("ttl_alert_handler", HANDLER)
ttl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ttl)

TOPIC = "arn:aws:sns:us-east-1:000000000000:fake-ttl-alerts"
TODAY = date(2026, 6, 15)
FILTER = [{"Key": "project", "Values": ["ai-systems-lab"]}]


def clock() -> datetime:
    return datetime(TODAY.year, TODAY.month, TODAY.day, 12, 0, tzinfo=UTC)


def _client(name: str):
    return boto3.client(name, region_name="us-east-1", config=Config(signature_version=UNSIGNED))


def _arn(n: int) -> str:
    return f"arn:aws:ec2:us-east-1:000000000000:instance/i-{n:017x}"


def _resource(arn: str, ttl_value: str | None, project: str = "ai-systems-lab") -> dict:
    tags = [{"Key": "project", "Value": project}]
    if ttl_value is not None:
        tags.append({"Key": "ttl", "Value": ttl_value})
    return {"ResourceARN": arn, "Tags": tags}


@pytest.fixture
def stubs(monkeypatch):
    monkeypatch.setenv(ttl.TOPIC_ENV, TOPIC)
    monkeypatch.delenv("LAB_TTL_ALERT_PROJECT_TAG", raising=False)
    tagging, sns = _client("resourcegroupstaggingapi"), _client("sns")
    with Stubber(tagging) as tag_stub, Stubber(sns) as sns_stub:
        yield tagging, sns, tag_stub, sns_stub
        tag_stub.assert_no_pending_responses()
        sns_stub.assert_no_pending_responses()


def _stub_page(tag_stub, resources, token_in=None, token_out="", tag_filter=FILTER):
    params = {"TagFilters": tag_filter}
    if token_in:
        params["PaginationToken"] = token_in
    tag_stub.add_response(
        "get_resources",
        {"ResourceTagMappingList": resources, "PaginationToken": token_out},
        params,
    )


def _stub_publish(sns_stub, topic=TOPIC, message=ANY):
    sns_stub.add_response(
        "publish",
        {"MessageId": "fake-message-id"},
        {"TopicArn": topic, "Subject": ttl.SUBJECT, "Message": message},
    )


def test_ttl_before_today_is_expired_and_published_once(stubs):
    tagging, sns, tag_stub, sns_stub = stubs
    arn = _arn(1)
    _stub_page(tag_stub, [_resource(arn, "2026-06-14")])
    _stub_page(tag_stub, [_resource(arn, "2026-06-14")])
    _stub_publish(sns_stub, message=f"{arn} ttl=2026-06-14 reason=expired")

    assert ttl.find_expired(tagging, TODAY) == [(arn, "2026-06-14", "expired")]
    assert ttl.check(tagging, sns, clock) == {"reported": 1}


@pytest.mark.parametrize("value", ["2026-06-16", "2026-06-15"], ids=["later", "today"])
def test_ttl_today_or_later_is_not_reported(stubs, value):
    tagging, sns, tag_stub, sns_stub = stubs
    _stub_page(tag_stub, [_resource(_arn(1), value)])
    _stub_page(tag_stub, [_resource(_arn(1), value)])

    assert ttl.find_expired(tagging, clock().date()) == []
    assert ttl.check(tagging, sns, clock) == {"reported": 0}


def test_ttl_none_is_ignored(stubs):
    tagging, sns, tag_stub, sns_stub = stubs
    _stub_page(tag_stub, [_resource(_arn(1), "none")])

    assert ttl.check(tagging, sns, clock) == {"reported": 0}


def test_missing_ttl_is_reported_as_missing(stubs):
    tagging, sns, tag_stub, sns_stub = stubs
    arn = _arn(1)
    _stub_page(tag_stub, [_resource(arn, None)])
    _stub_page(tag_stub, [_resource(arn, None)])
    _stub_publish(sns_stub, message=f"{arn} ttl=- reason=missing")

    assert ttl.find_expired(tagging, clock().date()) == [(arn, None, "missing")]
    assert ttl.check(tagging, sns, clock) == {"reported": 1}


@pytest.mark.parametrize("value", ["2026-13-01", "soon", "20260101", "2026-02-30", ""])
def test_malformed_ttl_is_reported_as_malformed(stubs, value):
    tagging, sns, tag_stub, sns_stub = stubs
    arn = _arn(1)
    _stub_page(tag_stub, [_resource(arn, value)])
    _stub_page(tag_stub, [_resource(arn, value)])
    _stub_publish(sns_stub, message=f"{arn} ttl={value} reason=malformed")

    assert ttl.find_expired(tagging, clock().date()) == [(arn, value, "malformed")]
    assert ttl.check(tagging, sns, clock) == {"reported": 1}


def test_pagination_follows_token_and_sorts_results(stubs):
    tagging, sns, tag_stub, sns_stub = stubs
    first, second = _arn(2), _arn(1)
    _stub_page(tag_stub, [_resource(first, "2026-01-01")], token_out="page-2")
    _stub_page(tag_stub, [_resource(second, None)], token_in="page-2")

    result = ttl.find_expired(tagging, clock().date())

    assert result == [(second, None, "missing"), (first, "2026-01-01", "expired")]
    tag_stub.assert_no_pending_responses()
    sns_stub.assert_no_pending_responses()


def test_nothing_expired_publishes_nothing(stubs):
    tagging, sns, tag_stub, sns_stub = stubs
    _stub_page(tag_stub, [_resource(_arn(1), "2027-01-01"), _resource(_arn(2), "none")])

    assert ttl.check(tagging, sns, clock) == {"reported": 0}
    sns_stub.assert_no_pending_responses()


def test_one_publish_lists_every_reported_resource(stubs):
    tagging, sns, tag_stub, sns_stub = stubs
    a, b, c = _arn(1), _arn(2), _arn(3)
    _stub_page(
        tag_stub,
        [_resource(c, "soon"), _resource(a, "2026-06-01"), _resource(b, "2099-01-01")],
    )
    _stub_publish(
        sns_stub, message=f"{a} ttl=2026-06-01 reason=expired\n{c} ttl=soon reason=malformed"
    )

    assert ttl.check(tagging, sns, clock) == {"reported": 2}


def test_project_tag_comes_from_env(stubs, monkeypatch):
    tagging, sns, tag_stub, sns_stub = stubs
    monkeypatch.setenv("LAB_TTL_ALERT_PROJECT_TAG", "example-lab")
    arn = _arn(1)
    # The stub only answers a request filtered on project=example-lab, standing in for the
    # tagging API returning just the resources that carry that tag value.
    _stub_page(
        tag_stub,
        [_resource(arn, "2026-06-14", project="example-lab")],
        tag_filter=[{"Key": "project", "Values": ["example-lab"]}],
    )

    assert ttl.find_expired(tagging, TODAY) == [(arn, "2026-06-14", "expired")]


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_project_tag_defaults_when_env_unset(stubs, monkeypatch, value):
    tagging, sns, tag_stub, sns_stub = stubs
    if value is not None:
        monkeypatch.setenv("LAB_TTL_ALERT_PROJECT_TAG", value)
    arn = _arn(1)
    _stub_page(
        tag_stub,
        [_resource(arn, "2026-06-14")],
        tag_filter=[{"Key": "project", "Values": ["ai-systems-lab"]}],
    )

    assert ttl.find_expired(tagging, TODAY) == [(arn, "2026-06-14", "expired")]


def test_topic_arn_comes_from_env(stubs, monkeypatch):
    tagging, sns, tag_stub, sns_stub = stubs
    topic = "arn:aws:sns:eu-west-1:111111111111:other-fake-topic"
    monkeypatch.setenv(ttl.TOPIC_ENV, topic)
    _stub_page(tag_stub, [_resource(_arn(1), "2026-06-14")])
    _stub_publish(sns_stub, topic=topic)

    ttl.check(tagging, sns, clock)


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_missing_topic_env_raises_before_any_aws_call(stubs, monkeypatch, value):
    tagging, sns, tag_stub, sns_stub = stubs
    if value is None:
        monkeypatch.delenv(ttl.TOPIC_ENV)
    else:
        monkeypatch.setenv(ttl.TOPIC_ENV, value)

    with pytest.raises(RuntimeError, match=ttl.TOPIC_ENV):
        ttl.check(tagging, sns, clock)
    with pytest.raises(RuntimeError, match="LAB_TTL_ALERT_TOPIC_ARN"):
        ttl.handler({}, None)


def test_handler_imports_only_stdlib_and_boto(stubs):
    allowed = set(sys.stdlib_module_names) | {"boto3", "botocore"}
    tree = ast.parse(HANDLER.read_text())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports are not allowed"
            roots.add(node.module.split(".")[0])
    assert roots, "expected handler.py to import something"
    assert roots <= allowed, f"non-stdlib imports: {sorted(roots - allowed)}"

import io
import json
import logging
import os
import socket

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.parsers import ResponseParserError
from botocore.stub import Stubber
from lab_serving.autoscaler.actuator import AsgActuator, DryRunActuator, ScaleActuator
from lab_serving.clock import VirtualClock
from lab_serving.composition import build_actuator
from lab_serving.settings import ServingSettings
from labkit.log import JsonFormatter
from labkit.settings import SettingsError, load_settings

ASG_NAME = "lab-serving-gpu-test"
LOGGER = "lab_serving.autoscaler"
# Fictitious: AWS error messages can hold ARNs and account IDs like this one.
FAKE_ARN = "arn:aws:autoscaling:eu-west-1:000000000000:autoScalingGroup:fictional"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith(("LAB_", "AWS_")):
            monkeypatch.delenv(name)
    # Keep real ~/.aws files out, and stop botocore probing EC2 metadata for credentials.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail the test if anything opens a network connection."""

    def refuse(*args, **kwargs):
        raise AssertionError("unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture(autouse=True)
def capture_info(caplog):
    caplog.set_level(logging.INFO)


@pytest.fixture
def client():
    return boto3.client(
        "autoscaling", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
    )


@pytest.fixture
def stubber(client):
    """Answers only the calls a test queued: any other call, or a missing one, fails."""
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()


@pytest.fixture
def actuator(client, stubber):
    return AsgActuator(ASG_NAME, client)


def params(n):
    return {"AutoScalingGroupName": ASG_NAME, "DesiredCapacity": n, "HonorCooldown": False}


def expect(stubber, n):
    stubber.add_response("set_desired_capacity", {}, params(n))


def expect_error(stubber, n, code="ScalingActivityInProgress"):
    stubber.add_client_error(
        "set_desired_capacity",
        service_error_code=code,
        service_message=f"refused for {FAKE_ARN}",
        expected_params=params(n),
    )


class RaisingClient:
    """Raises a fixed exception, for failures a Stubber can't produce."""

    def __init__(self, exc):
        self._exc = exc

    def set_desired_capacity(self, **kwargs):
        raise self._exc


def extras(record):
    blank = vars(logging.LogRecord("", 0, "", 0, "", None, None))
    return {k: v for k, v in vars(record).items() if k not in {*blank, "message", "asctime"}}


# --- requests ---


def test_sends_exactly_the_group_count_and_no_cooldown(actuator, stubber):
    expect(stubber, 3)

    port: ScaleActuator = actuator
    assert port.set_desired(3, "scale up: backlog") is None


def test_zero_is_a_valid_count_and_is_sent_on_the_first_call(actuator, stubber):
    expect(stubber, 0)

    actuator.set_desired(0, "scale down")


def test_unchanged_count_makes_no_second_request(actuator, stubber, caplog):
    expect(stubber, 3)

    actuator.set_desired(3, "scale up")
    actuator.set_desired(3, "hold")

    assert len(caplog.records) == 1


def test_each_different_count_makes_a_new_request(actuator, stubber):
    for n in (3, 2, 3):
        expect(stubber, n)

    for n in (3, 2, 3):
        actuator.set_desired(n, "r")


def test_last_count_is_per_instance_so_a_restart_sends_again(client, stubber):
    expect(stubber, 3)
    expect(stubber, 3)

    AsgActuator(ASG_NAME, client).set_desired(3, "r")
    AsgActuator(ASG_NAME, client).set_desired(3, "r")


@pytest.mark.parametrize("bad", [-1, True, False, 2.0, 2.5, "2", None])
def test_a_value_that_is_not_a_count_is_refused_without_a_request(actuator, stubber, caplog, bad):
    with pytest.raises(ValueError, match="non-negative integer"):
        actuator.set_desired(bad, "r")

    assert caplog.records == []


@pytest.mark.parametrize(("last", "bad"), [(1, True), (0, False), (2, 2.0)])
def test_a_non_integer_equal_to_the_last_count_is_still_refused(actuator, stubber, last, bad):
    expect(stubber, last)
    actuator.set_desired(last, "r")

    with pytest.raises(ValueError, match="non-negative integer"):
        actuator.set_desired(bad, "r")


# --- failures ---


def test_client_error_is_logged_and_reraised(actuator, stubber, caplog):
    expect_error(stubber, 4)

    with pytest.raises(ClientError) as excinfo:
        actuator.set_desired(4, "scale up")

    assert excinfo.value.response["Error"]["Code"] == "ScalingActivityInProgress"
    [record] = caplog.records
    assert (record.name, record.levelno) == (LOGGER, logging.ERROR)
    assert extras(record) == {
        "asg_name": ASG_NAME,
        "desired": 4,
        "error": "ScalingActivityInProgress",
    }


def test_failed_count_is_sent_again_until_it_succeeds(actuator, stubber):
    expect_error(stubber, 4)
    expect(stubber, 4)

    with pytest.raises(ClientError):
        actuator.set_desired(4, "r")
    actuator.set_desired(4, "r")
    actuator.set_desired(4, "r")


def test_after_a_failure_the_last_successful_count_is_sent_again(actuator, stubber):
    # AWS may have applied the call that failed, so the group may not be at 1 any more.
    expect(stubber, 1)
    expect_error(stubber, 4)
    expect(stubber, 1)

    actuator.set_desired(1, "r")
    with pytest.raises(ClientError):
        actuator.set_desired(4, "r")
    actuator.set_desired(1, "r")


def test_count_above_the_group_maximum_is_reraised_without_another_try(actuator, stubber, caplog):
    expect_error(stubber, 99, code="ValidationError")

    with pytest.raises(ClientError, match="ValidationError"):
        actuator.set_desired(99, "scale up")

    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert (record.desired, record.error) == (99, "ValidationError")


def test_aws_message_text_is_never_logged(actuator, stubber, caplog):
    expect_error(stubber, 4, code="ValidationError")

    with pytest.raises(ClientError, match=FAKE_ARN):
        actuator.set_desired(4, "r")

    [record] = caplog.records
    assert record.exc_info is None
    line = JsonFormatter("lab-serving-autoscaler").format(record)
    assert json.loads(line)["error"] == "ValidationError"
    assert FAKE_ARN not in line


@pytest.mark.parametrize(
    "exc",
    [
        EndpointConnectionError(endpoint_url=f"https://autoscaling.test/{FAKE_ARN}"),
        # Not a BotoCoreError: botocore raises it for a response it can't parse.
        ResponseParserError(f"bad response: {FAKE_ARN}"),
        ClientError({"Error": {"Message": FAKE_ARN}}, "SetDesiredCapacity"),
    ],
    ids=["no-connection", "unparsable-response", "no-code"],
)
def test_failure_without_an_error_code_logs_the_type_name(caplog, exc):
    with pytest.raises(type(exc)) as excinfo:
        AsgActuator(ASG_NAME, RaisingClient(exc)).set_desired(4, "r")

    assert excinfo.value is exc
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert extras(record) == {"asg_name": ASG_NAME, "desired": 4, "error": type(exc).__name__}
    assert FAKE_ARN not in JsonFormatter("lab-serving-autoscaler").format(record)


def test_success_is_one_info_record_with_group_count_and_reason(actuator, stubber, caplog):
    expect(stubber, 3)

    actuator.set_desired(3, "scale up: backlog")

    [record] = caplog.records
    assert (record.name, record.levelno) == (LOGGER, logging.INFO)
    assert extras(record) == {"asg_name": ASG_NAME, "desired": 3, "reason": "scale up: backlog"}


# --- build_actuator ---


def test_default_setting_builds_a_dry_run_actuator_on_the_given_stream_and_clock():
    stream = io.StringIO()

    actuator = build_actuator(load_settings(ServingSettings), stream, VirtualClock(start=7.0))

    assert isinstance(actuator, DryRunActuator)
    actuator.set_desired(2, "r")
    assert json.loads(stream.getvalue()) == {"ts": 7.0, "desired": 2, "reason": "r"}


def test_dry_run_is_built_even_when_a_group_is_named(monkeypatch):
    monkeypatch.setenv("LAB_AUTOSCALER_ACTUATOR", "dry_run")
    monkeypatch.setenv("LAB_ASG_NAME", ASG_NAME)

    actuator = build_actuator(load_settings(ServingSettings), io.StringIO())

    assert isinstance(actuator, DryRunActuator)


def test_asg_setting_builds_an_asg_actuator_from_settings(monkeypatch):
    monkeypatch.setenv("LAB_AUTOSCALER_ACTUATOR", "asg")
    monkeypatch.setenv("LAB_ASG_NAME", ASG_NAME)
    monkeypatch.setenv("LAB_AWS_REGION", "eu-west-1")
    stream = io.StringIO()

    actuator = build_actuator(load_settings(ServingSettings), stream)

    assert isinstance(actuator, AsgActuator)
    meta = actuator._client.meta
    assert meta.service_model.service_name == "autoscaling"
    assert meta.region_name == "eu-west-1"
    assert meta.config.connect_timeout == 5
    assert meta.config.read_timeout == 10
    assert meta.config.retries["total_max_attempts"] == 3
    assert meta.config.retries["mode"] == "standard"

    with Stubber(actuator._client) as stub:
        expect(stub, 2)
        actuator.set_desired(2, "r")
        stub.assert_no_pending_responses()
    assert stream.getvalue() == ""


@pytest.mark.parametrize("name", [None, ""], ids=["unset", "empty"])
def test_asg_without_a_name_names_both_variables(name):
    # model_construct skips the settings validator that normally catches this first.
    settings = ServingSettings.model_construct(autoscaler_actuator="asg", asg_name=name)

    with pytest.raises(SettingsError) as excinfo:
        build_actuator(settings, io.StringIO())

    assert "LAB_AUTOSCALER_ACTUATOR" in str(excinfo.value)
    assert "LAB_ASG_NAME" in str(excinfo.value)

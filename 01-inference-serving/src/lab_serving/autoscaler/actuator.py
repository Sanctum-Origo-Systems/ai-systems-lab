"""Where scale decisions go.

ScaleActuator is the port a policy loop calls with each decision. DryRunActuator, the
default, logs each decision as one JSON line and changes nothing else, so running the
autoscaler on a laptop never resizes anything. AsgActuator sets the desired count of an
EC2 Auto Scaling group.

The AWS SDK is imported only inside the functions that need it, so the dry-run path
works without it.
"""

import json
import logging
from typing import TYPE_CHECKING, Protocol, TextIO

from lab_serving.clock import Clock, SystemClock

if TYPE_CHECKING:
    from botocore.client import BaseClient

_logger = logging.getLogger("lab_serving.autoscaler")


class ScaleActuator(Protocol):
    def set_desired(self, n: int, reason: str) -> None: ...


class DryRunActuator:
    """Writes {"ts", "desired", "reason"} as one JSON line per call to stream."""

    def __init__(self, stream: TextIO, clock: Clock | None = None) -> None:
        self._stream = stream
        self._clock = clock if clock is not None else SystemClock()

    def set_desired(self, n: int, reason: str) -> None:
        line = json.dumps({"ts": self._clock.now(), "desired": n, "reason": reason})
        self._stream.write(line + "\n")
        self._stream.flush()


def autoscaling_client(region: str) -> "BaseClient":
    """Build an autoscaling client. Setting a fixed count is safe to repeat, so it retries."""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "autoscaling",
        region_name=region,
        config=Config(
            connect_timeout=5,
            read_timeout=10,
            retries={"total_max_attempts": 3, "mode": "standard"},
        ),
    )


def _describe(exc: Exception) -> str:
    """The AWS error code, or the exception type. Never the message text."""
    from botocore.exceptions import ClientError

    code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
    return code or type(exc).__name__


class AsgActuator:
    """Sets an Auto Scaling group's desired count, skipping a count it has already set.

    The last count set is kept in memory only, and the group is never read. A failed call
    clears it, because a call that timed out may still have been applied: skipping the next
    count then could leave the group, and its cost, at the one that seemed to fail. The count
    is passed on as given: the policy clamps it, and AWS refuses one outside the group's limits.
    """

    def __init__(self, asg_name: str, client: "BaseClient") -> None:
        self._asg_name = asg_name
        self._client = client
        self._last_set: int | None = None

    def set_desired(self, n: int, reason: str) -> None:
        # Checked before the comparison below, because True == 1 and 2.0 == 2.
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ValueError(f"desired count must be a non-negative integer, got {n!r}")
        if n == self._last_set:
            return
        self._last_set = None
        try:
            self._client.set_desired_capacity(
                AutoScalingGroupName=self._asg_name, DesiredCapacity=n, HonorCooldown=False
            )
        except Exception as exc:
            # Not just ClientError and BotoCoreError: botocore's parser errors are neither.
            # No exc_info: AWS's message text can hold ARNs and account IDs.
            _logger.error(
                "setting desired capacity failed",
                extra={"asg_name": self._asg_name, "desired": n, "error": _describe(exc)},
            )
            raise
        self._last_set = n
        _logger.info(
            "desired capacity set",
            extra={"asg_name": self._asg_name, "desired": n, "reason": reason},
        )

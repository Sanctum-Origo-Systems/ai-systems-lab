"""Where scale decisions go.

ScaleActuator is the port a policy loop calls with each decision. Locally the
only implementation is DryRunActuator, which logs each decision as one JSON line
and changes nothing else, so running the autoscaler on a laptop never resizes
anything.
"""

import json
from typing import Protocol, TextIO

from lab_serving.clock import Clock, SystemClock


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

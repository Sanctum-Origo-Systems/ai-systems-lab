"""Turning an HTTP request into a GenerateRequest, and the answers to one that is refused.

/v1/generate and /v1/jobs take the same body and headers. Both use these helpers, so they
accept the same requests and refuse the others with the same answers. Nothing here
counts, logs or holds anything: that is the route's job.
"""

import json
import re
from typing import Literal, NoReturn

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from labkit import request_id
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect

from lab_serving.admission.body import BodyTooLarge, read_limited_body
from lab_serving.admission.estimate import estimate_prompt_tokens
from lab_serving.admission.policy import Decision
from lab_serving.admission.quotas import (
    CALLER_HEADER,
    PRIORITY_NOT_ALLOWED,
    PRIORITY_STATUS,
    QUOTA_STATUS,
    read_caller,
)
from lab_serving.admission.streaming import DEADLINE_EXCEEDED
from lab_serving.backends.base import GenerateRequest

MAX_OUTPUT_TOKENS = 4096

DEADLINE_HEADER = "X-Lab-Deadline"
# Epoch seconds. Eleven digits reach the year 5138, so a millisecond timestamp is refused
# instead of meaning "never". float() alone would accept nan, inf, signs and exponents.
_DEADLINE = re.compile(r"[0-9]{1,11}(\.[0-9]{1,9})?")


class _GenerateBody(BaseModel):
    """The request body. Strict, so "16", true and 16.0 are not integers."""

    model_config = ConfigDict(strict=True, extra="ignore")

    prompt: str = Field(min_length=1)
    max_tokens: int = Field(ge=1, le=MAX_OUTPUT_TOKENS)
    priority: Literal["interactive", "batch"] = "interactive"


async def read_request(http_request: Request, max_bytes: int) -> GenerateRequest | Response:
    """The request the client sent, or the 400, 413 or 422 that refuses it.

    The deadline is only parsed. Whether it has passed is for the caller to check, once
    the body has arrived.
    """
    try:
        deadline = _read_deadline(http_request)
    except ValueError:
        return JSONResponse({"error": "invalid_deadline"}, 400)
    try:
        body = await _read_body(http_request, max_bytes)
    except BodyTooLarge:
        # Without the header the server would receive the rest of the upload to reuse
        # the connection.
        return JSONResponse({"error": "request_too_large"}, 413, headers={"Connection": "close"})
    if not isinstance(body, _GenerateBody):
        return JSONResponse({"error": "invalid_request", "fields": body}, 422)
    return GenerateRequest(
        request_id=request_id.current(),
        prompt=body.prompt,
        max_tokens=body.max_tokens,
        prompt_tokens=estimate_prompt_tokens(body.prompt),
        priority=body.priority,
        caller=read_caller(http_request.headers.getlist(CALLER_HEADER)),
        deadline=deadline,
    )


def deadline_exceeded() -> Response:
    """The answer to a request whose deadline passed before any work began."""
    return JSONResponse({"error": DEADLINE_EXCEEDED}, 504)


def over_quota(decision: Decision) -> Response:
    """The 403 or 429 for a QuotaBook rejection. The decision's reason is not sent."""
    if decision.status == PRIORITY_STATUS:
        return JSONResponse({"error": PRIORITY_NOT_ALLOWED}, PRIORITY_STATUS)
    headers = {}
    if decision.retry_after_s is not None:
        headers["Retry-After"] = str(decision.retry_after_s)
    return JSONResponse({"error": "over_quota"}, QUOTA_STATUS, headers=headers)


def _read_deadline(request: Request) -> float | None:
    """The X-Lab-Deadline value, or None without one. Raises ValueError if it is malformed."""
    values = request.headers.getlist(DEADLINE_HEADER)
    if not values:
        return None
    if len(values) > 1 or _DEADLINE.fullmatch(values[0]) is None:
        raise ValueError(f"{DEADLINE_HEADER} must be one epoch time in seconds")
    return float(values[0])


async def _read_body(request: Request, limit: int) -> _GenerateBody | list[str]:
    """The valid body, or the sorted names of the fields that failed.

    The list is empty when there is no JSON object to check. Raises BodyTooLarge if the
    body is over limit bytes. FastAPI's own body parsing isn't used because it answers 400
    for invalid UTF-8 and quotes the input in its 422.
    """
    if not _is_json(request.headers.get("content-type", "")):
        return []
    try:
        # Decoded here because json.loads(bytes) would also accept UTF-16 and UTF-32.
        text = (await read_limited_body(request, limit)).decode("utf-8")
        payload = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError, ClientDisconnect):
        return []
    if not isinstance(payload, dict):
        return []
    try:
        return _GenerateBody.model_validate(payload)
    except ValidationError as exc:
        return sorted({str(error["loc"][0]) for error in exc.errors(include_input=False)})


def _is_json(content_type: str) -> bool:
    media_type = content_type.partition(";")[0].strip().lower()
    return media_type == "application/json" or (
        media_type.startswith("application/") and media_type.endswith("+json")
    )


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not JSON")

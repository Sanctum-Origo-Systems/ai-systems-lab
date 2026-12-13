"""Reading a request body without letting it grow past a limit in memory.

A route that takes a body calls read_limited_body and answers BodyTooLarge with a 413.
"""

from contextlib import aclosing

from starlette.requests import Request


class BodyTooLarge(Exception):
    """The body is over the limit. The message never holds any of the body."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"the request body is over the limit of {limit} bytes")


async def read_limited_body(request: Request, limit: int) -> bytes:
    """The body, or BodyTooLarge as soon as it is known to be over limit bytes.

    A Content-Length over the limit is refused without reading anything. A lower, missing
    or malformed one is not trusted: the bytes that arrive decide.
    """
    declared = _declared_length(request)
    if declared is not None and declared > limit:
        raise BodyTooLarge(limit)
    # One buffer, because a list of tiny chunks would take many times the limit in memory.
    body = bytearray()
    async with aclosing(request.stream()) as chunks:
        async for chunk in chunks:
            if len(body) + len(chunk) > limit:
                raise BodyTooLarge(limit)
            body += chunk
    return bytes(body)


def _declared_length(request: Request) -> int | None:
    value = request.headers.get("content-length", "")
    # int() alone would also accept signs, underscores and non-ASCII digits.
    if not (value.isascii() and value.isdigit()):
        return None
    try:
        return int(value)
    except ValueError:  # More digits than int() converts.
        return None

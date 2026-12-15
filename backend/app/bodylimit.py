"""Refuse request bodies over a fixed size before anything parses them.

The largest legitimate body is one payment event or one Razorpay webhook, a
few kilobytes. Batch sizes travel in the query string.
"""

from fastapi import HTTPException

MAX_BODY_BYTES = 64 * 1024

_TOO_LARGE = HTTPException(status_code=413, detail="Request body too large")


class BodySizeLimit:
    """ASGI middleware: 413 for a declared or streamed body over the limit."""

    def __init__(self, app, limit: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            return await _send_413(send)

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    # FastAPI passes an HTTPException from body reading through
                    # unchanged, so this reaches the client as 413.
                    raise _TOO_LARGE
            return message

        await self.app(scope, limited_receive, send)


async def _send_413(send) -> None:
    body = b'{"detail":"Request body too large"}'
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})

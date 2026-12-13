import json
import logging
import os

from fastapi import FastAPI
from api.execute import router as execute_router
from api.health import router as health_router

app = FastAPI(
    title="Stellarator Engine - Python Calculation Sandbox API",
    description="A secure environment for executing general Python and scientific calculation code."
)

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())


class MaxRequestBodySizeMiddleware:
    def __init__(self, app, max_body_bytes: int | None = None):
        self.app = app
        self.max_body_bytes = max_body_bytes or int(
            os.environ.get("MAX_REQUEST_BODY_BYTES", str(50 * 1024 * 1024))
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
                if declared_length < 0 or declared_length > self.max_body_bytes:
                    await self._reject(send)
                    return
            except ValueError:
                await self._reject(send)
                return

        consumed = 0

        async def limited_receive():
            nonlocal consumed
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > self.max_body_bytes:
                    raise _RequestBodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _RequestBodyTooLarge:
            await self._reject(send)

    @staticmethod
    async def _reject(send):
        body = json.dumps({"detail": "Request body too large"}).encode()
        await send({"type": "http.response.start", "status": 413, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


class _RequestBodyTooLarge(Exception):
    pass


app.add_middleware(MaxRequestBodySizeMiddleware)

app.include_router(execute_router)
app.include_router(health_router)


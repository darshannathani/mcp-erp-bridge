"""The HTTP side of the MCP server."""

import asyncio
import contextlib
import hmac
import json
import logging

from fastapi import FastAPI, Request, Response

from bridge.config import Settings
from bridge.mcp import McpServer, Tool

log = logging.getLogger(__name__)


def create_app(settings: Settings, tools: list[Tool], worker=None) -> FastAPI:
    """Build the app. A worker has async start_up() and run_forever()."""
    server = McpServer(tools, settings.limits.tool_calls_per_minute)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if worker is None:
            yield
            return
        await worker.start_up()
        task = asyncio.create_task(worker.run_forever())
        task.add_done_callback(_report_crash)
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def check_origin(request: Request, call_next):
        # Stops a web page in the user's browser from reaching a local server.
        origin = request.headers.get("origin")
        if origin is not None and origin not in settings.allowed_origins:
            return Response(status_code=403)
        return await call_next(request)

    @app.post("/mcp")
    async def mcp(request: Request) -> Response:
        agent = _agent_for(request.headers.get("authorization", ""), settings.agent_tokens)
        if agent is None:
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        status, answer = await server.handle(request.headers, await request.body(), agent)
        if status == 202:
            return Response(status_code=202)
        # ASCII output: an echoed lone surrogate cannot be encoded as UTF-8.
        return Response(json.dumps(answer), status, media_type="application/json")

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    return app


def _agent_for(authorization: str, agent_tokens: dict[str, str]) -> str | None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    for name, expected in agent_tokens.items():
        if hmac.compare_digest(token.encode(), expected.encode()):
            return name
    return None


def _report_crash(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        # Type only: the message may hold a secret.
        log.error("The worker stopped with %s", type(task.exception()).__name__)

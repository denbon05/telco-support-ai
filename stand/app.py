"""The stand: the simulated carrier's services in one process.

    python -m stand.app        # http://127.0.0.1:8100

Inside:

  /token, /jwks.json            the demo token issuer (stand/issuer.py)
  /crm/mcp /billing/mcp /kb/mcp the read MCP servers (stand/crm|billing|kb.py)
  /mock/...                     REST mocks of the CRM, billing, tickets (stand/rest.py)
  /                             the web chat (stand/web/index.html) and the operator page

Each read MCP server checks the Bearer token itself: the SDK's middleware,
set up by core.server_auth, answers 401 with a WWW-Authenticate header that
links the resource metadata.

Before the start: make infra && make migrate && make seed.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from core import config, db
from core.server_auth import build_root_metadata_routes
from stand import billing, crm, kb, rest
from stand.issuer import issuer_routes

WEB_DIR = Path(__file__).resolve().parent / "web"


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "stand"})


@asynccontextmanager
async def lifespan(app):
    """Run the MCP session managers and the database pool in uvicorn's loop."""
    managers = [
        server.session_manager.run()
        for server in (crm.crm, billing.billing, kb.kb)
    ]
    async with db.open_pool():
        for manager in managers:
            await manager.__aenter__()
        try:
            yield
        finally:
            for manager in managers:
                await manager.__aexit__(None, None, None)


def build_app() -> Starlette:
    routes = [
        Route("/health", health, methods=["GET"]),
        *issuer_routes(),
        *rest.mock_routes(),
        # The resource metadata where the 401 answers point: see the function.
        *build_root_metadata_routes(crm.crm),
        *build_root_metadata_routes(billing.billing),
        *build_root_metadata_routes(kb.kb),
        Mount("/crm", app=crm.crm.streamable_http_app()),
        Mount("/billing", app=billing.billing.streamable_http_app()),
        Mount("/kb", app=kb.kb.streamable_http_app()),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


if __name__ == "__main__":
    uvicorn.run(
        build_app(),
        host="127.0.0.1",
        port=config.STAND_PORT,
        log_level="warning",
    )

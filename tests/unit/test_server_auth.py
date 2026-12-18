"""The resource metadata a 401 answer points to. No services are needed."""

import asyncio
from collections.abc import Callable
from urllib.parse import urlparse

import httpx2
import pytest
from mcp.server.auth.routes import build_resource_metadata_url
from pydantic import AnyHttpUrl
from starlette.applications import Starlette

from actions import server as actions_server
from core import config
from mock_carrier import app as mock_carrier_app


async def get_from_app(app: Starlette, path: str) -> httpx2.Response:
    """Return the app's answer to a GET of the path."""
    # The client calls the app directly, without a server.
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(path)


@pytest.mark.parametrize(
    ("build_app", "resource_key"),
    [
        (actions_server.build_app, "actions"),
        (mock_carrier_app.build_app, "crm"),
        (mock_carrier_app.build_app, "billing"),
        (mock_carrier_app.build_app, "kb"),
    ],
)
def test_metadata_is_served_where_the_401_link_points(
    build_app: Callable[[], Starlette], resource_key: str
):
    """The link's path gives the same metadata as the MCP app's own route."""
    resource = config.RESOURCE_URI_BY_KEY[resource_key]
    # The path a 401 answer's resource_metadata link names.
    link_path = urlparse(
        str(build_resource_metadata_url(AnyHttpUrl(resource)))
    ).path
    # The MCP app is mounted under the resource's path, and so is its route.
    mounted_path = urlparse(resource).path + link_path
    app = build_app()

    at_link = asyncio.run(get_from_app(app, link_path))
    at_mount = asyncio.run(get_from_app(app, mounted_path))

    assert at_link.status_code == 200
    assert at_link.json() == at_mount.json()

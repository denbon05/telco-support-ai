"""A session's tokens: one per MCP server (resource), issued anew on demand.

RFC 8707 (resource indicators): a token names the one server it is for. A
client must not send a server a token meant for another, and the server
must refuse one. So a session holds a token for each resource; they share a
lifetime, the session's.

When a token expires mid-dialog, the next call gets a 401, the client gets a
new token from the issuer and retries; the subscriber notices nothing.
force_short() is a stand command for the demo: it reissues every token with
a one-second lifetime.
"""

from __future__ import annotations

import httpx2
import jwt as pyjwt

from core import config


class Tokens:
    """A session's token cache: resource key → access token."""

    def __init__(self, user_name: str) -> None:
        self.user_name = user_name
        self._tokens: dict[str, str] = {}
        self._claims: dict[str, dict] = {}

    async def claims(self, resource_key: str = "crm") -> dict:
        """Return the claims of the session's token for a server."""
        if resource_key not in self._claims:
            await self.get(resource_key)
        return self._claims[resource_key]

    async def get(self, resource_key: str) -> str:
        """Return the token for one server, issued on the first request."""
        if resource_key not in self._tokens:
            await self._request(resource_key, ttl_sec=config.TOKEN_TTL_SEC)
        return self._tokens[resource_key]

    async def refresh(self, resource_key: str) -> str:
        """Issue the token anew after a 401; the old one is never used again."""
        self._tokens.pop(resource_key, None)
        self._claims.pop(resource_key, None)
        token = await self.get(resource_key)
        return token

    async def force_short(self) -> None:
        """Reissue every token with a one-second lifetime: a stand command."""
        for key in list(self._tokens):
            await self._request(key, ttl_sec=1)

    async def _request(self, resource_key: str, ttl_sec: int) -> None:
        resource = config.RESOURCE_URI_BY_KEY[resource_key]
        async with httpx2.AsyncClient(trust_env=False, timeout=10) as client:
            response = await client.post(
                f"{config.ISSUER_URL}/token",
                json={
                    "resource": resource,
                    "user": self.user_name,
                    "ttl_sec": ttl_sec,
                },
            )
            response.raise_for_status()
            token = response.json()["access_token"]
        self._tokens[resource_key] = token
        self._claims[resource_key] = pyjwt.decode(
            token, options={"verify_signature": False}
        )

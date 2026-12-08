"""Token checks on an MCP server: the server doesn't trust its caller.

Each MCP server in the stack is an OAuth 2.1 resource server: it checks the
incoming Bearer token itself. The signature must match the issuer's public
key (JWKS), the issuer (iss) and audience (aud) must be its own, and the
token must not have expired (exp). A bad signature, another issuer, a token
for another server or an expired one gets a 401, and the call doesn't run.

The key cache (JwkCache) fetches the keys the issuer publishes and fetches
them again for an unknown key id (kid), so the issuer can change its key
without restarting the servers. The fetch bypasses any system proxy.
"""

from __future__ import annotations

import time

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt.algorithms import RSAAlgorithm
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.routes import create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl
from starlette.routing import Route

from core.config import ISSUER_URL
from core.logging import get_logger

logger = get_logger(__name__)


class JwkCache:
    """The issuer's public keys: fetched, cached and fetched again on a change."""

    def __init__(self, jwks_url: str) -> None:
        self.jwks_url = jwks_url
        self._keys: dict[str, dict] = {}
        self._fetched_at = 0.0

    async def _fetch(self) -> None:
        async with httpx2.AsyncClient(trust_env=False, timeout=10) as client:
            response = await client.get(self.jwks_url)
            response.raise_for_status()
        self._keys = {
            jwk["kid"]: jwk
            for jwk in response.json()["keys"]
            if jwk.get("use", "sig") == "sig"
        }
        self._fetched_at = time.monotonic()
        # Shows when the server picks up a new key of the issuer.
        logger.debug("jwks_fetched", kids=sorted(self._keys))

    async def get(self, kid: str | None) -> dict:
        if not self._keys or (kid and kid not in self._keys):
            await self._fetch()
        # A token without a kid can only mean the issuer's single key.
        if kid is None and len(self._keys) == 1:
            return next(iter(self._keys.values()))
        # An empty key can't check the signature, so the call gets a 401.
        return self._keys.get(kid, {}) if kid else {}


class JwtVerifier(TokenVerifier):
    """A token verifier for an MCP server: only its own audience and issuer.

    The AccessToken it returns carries the token's claims to the tool's code
    (get_access_token()), so a tool reads the subject from the call's
    verified token, never from its arguments.
    """

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.jwks = JwkCache(f"{ISSUER_URL}/jwks.json")

    async def verify_bearer(self, token: str) -> dict | None:
        """Return the claims of a valid Bearer token, or None.

        Four checks: the signature against the JWKS key, the issuer, the
        audience and the expiry. If any fails, the SDK answers 401 with a
        link to the resource metadata.
        """
        try:
            header = jwt.get_unverified_header(token)
            key = await self.jwks.get(header.get("kid"))
            if not key:
                logger.warning(
                    "token_rejected",
                    reason="unknown_kid",
                    kid=header.get("kid"),
                )
                return None
            public_key = RSAAlgorithm.from_jwk(key)
            if not isinstance(
                public_key, RSAPublicKey
            ):  # JWKS publishes public keys only
                logger.warning("token_rejected", reason="not_rsa_key")
                return None
            claims = jwt.decode(
                token,
                key=public_key,
                algorithms=["RS256"],
                audience=self.resource,
                issuer=ISSUER_URL,
            )
        except (jwt.PyJWTError, httpx2.HTTPError) as error:
            # A malformed token or unreachable keys: the call doesn't run.
            logger.warning("token_rejected", reason=type(error).__name__)
            return None
        logger.debug(
            "token_accepted", sub=claims.get("sub"), aud=claims.get("aud")
        )
        return claims

    async def verify_token(self, token: str) -> AccessToken | None:
        claims = await self.verify_bearer(token)
        if claims is None:
            return None
        return AccessToken(
            token=token,
            client_id="demo-backend",
            scopes=claims.get("scope", "").split(),
            expires_at=claims.get("exp"),
            resource=claims.get("aud"),
            subject=claims.get("sub"),
            claims=claims,
        )


def make_mcp_server(name: str, *, resource: str, instructions: str = ""):
    """Return an MCP server that checks tokens, a resource server per the spec.

    From these settings the SDK adds the middleware itself: a Bearer check on
    every request, the token's audience bound to this server
    (validate_token_resource), a 401 whose WWW-Authenticate header links the
    resource metadata, and that metadata. RFC 9728 (protected resource
    metadata): a server publishes which issuer its tokens must come from.
    """
    server = MCPServer(
        name=name,
        instructions=instructions or None,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(ISSUER_URL),
            resource_server_url=AnyHttpUrl(resource),
            validate_token_resource=True,
        ),
        token_verifier=JwtVerifier(resource),
    )
    return server


def build_root_metadata_routes(server: MCPServer) -> list[Route]:
    """Return routes that serve a server's resource metadata at the host root.

    The 401 answer's `resource_metadata` link puts the metadata at
    /.well-known/oauth-protected-resource/<path>, at the root of the host, as
    RFC 9728 asks for a resource with a path. The SDK serves it inside the MCP
    app, so when the app is mounted under /<path> the metadata ends up at
    /<path>/.well-known/... and the link answers 404. These routes serve the
    same metadata where the link points.
    """
    auth = server.settings.auth
    # A server without auth has no metadata to serve.
    if auth is None or auth.resource_server_url is None:
        return []
    return create_protected_resource_routes(
        resource_url=auth.resource_server_url,
        authorization_servers=[auth.issuer_url],
        scopes_supported=auth.required_scopes,
    )

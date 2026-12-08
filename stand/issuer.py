"""The demo issuer of JWTs.

It issues tokens signed with a private key (RS256) and publishes the public
keys (JWKS): all a server needs to check a signature on its own. The key can
change without touching the servers: they fetch the JWKS again.

A limit of the demo: the full OAuth 2.1 flow (consent, browser redirects,
PKCE) is product authentication and is not here. The backend is a trusted
client: it asks for a token for one user and one MCP server (the `resource`
parameter of RFC 8707, resource indicators: a token names the one server it
is for). The checking side, the MCP servers, works as in production.
"""

from __future__ import annotations

import secrets
import time

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core import db
from core.config import ISSUER_URL, TOKEN_TTL_SEC

# Every start makes a new key, so it gets a new id: a server that cached the
# old key sees an unknown id and fetches the keys again, with no restart.
KID = f"issuer-key-{secrets.token_hex(4)}"

_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

_PRIVATE_PEM = _private_key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)

_PUBLIC_JWK: dict = RSAAlgorithm.to_jwk(_private_key.public_key(), as_dict=True)
_PUBLIC_JWK.update({"kid": KID, "alg": "RS256", "use": "sig"})


def issue_token(
    *, resource: str, sub: str, role: str, scopes: list[str], ttl_sec: int
) -> tuple[str, int]:
    """Return a token for one server, its audience (aud) set to the resource."""
    now = int(time.time())
    claims = {
        "iss": ISSUER_URL,
        "sub": sub,
        "aud": resource,
        "role": role,
        "scope": " ".join(scopes),
        "iat": now,
        "exp": now + ttl_sec,
    }
    token = jwt.encode(
        claims, _PRIVATE_PEM, algorithm="RS256", headers={"kid": KID}
    )
    return token, claims["exp"]


async def token_endpoint(request: Request) -> JSONResponse:
    """POST /token: the trusted backend asks for a user's token.

    Body: {"resource": "...", "user": "anna-client", "ttl_sec": 3600}.
    The users and their roles are in the users table (no passwords).
    """
    body = await request.json()
    user_name = body.get("user", "")
    resource = body.get("resource", "")
    ttl = int(body.get("ttl_sec", TOKEN_TTL_SEC))

    user = await db.fetchone(
        "SELECT sub, role, scopes FROM users WHERE login = %s", (user_name,)
    )
    if user is None or not resource:
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    token, exp = issue_token(
        resource=resource,
        sub=user["sub"],
        role=user["role"],
        scopes=list(user["scopes"]),
        ttl_sec=ttl,
    )
    return JSONResponse(
        {"access_token": token, "token_type": "Bearer", "expires_at": exp}
    )


async def jwks_endpoint(request: Request) -> JSONResponse:
    """GET /jwks.json: the issuer's public keys."""
    return JSONResponse({"keys": [_PUBLIC_JWK]})


def issuer_routes() -> list[Route]:
    return [
        Route("/token", token_endpoint, methods=["POST"]),
        Route("/jwks.json", jwks_endpoint, methods=["GET"]),
    ]
